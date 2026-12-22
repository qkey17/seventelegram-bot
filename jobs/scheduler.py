"""An in-memory, round-robin scheduler for local emoji processing."""

import asyncio
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial
import logging
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from threading import Event
from typing import AsyncContextManager, Literal
from uuid import uuid4

from converter.core import ConversionError, Options, convert
from jobs.results import (FAILURE_SAMPLE_LIMIT, Batch, DeliveryFile, DeliveryLimit, MAX_ARCHIVE_BYTES, PART_ITEMS,
                          archive_name, failure_line)
from jobs.spool import Spool
from seven_tv.api import Emote, SevenTVError, Target

LOG = logging.getLogger(__name__)
SCRATCH_BYTES = 32 * 1024 * 1024
STATIC_BYTES = 64 * 1024
DEFAULT_ARCHIVE_BYTES = MAX_ARCHIVE_BYTES
FILE_OVERHEAD = 4096
RESOURCE_WAIT_NOTICE_SECONDS = 5
ResultState = Literal["success", "failed", "cancelled", "unprocessed"]
Notify = Callable[["Job"], Awaitable[None]]
Send = Callable[[DeliveryFile, int | None, bool], Awaitable[None]]
Finish = Callable[["JobResult"], Awaitable[None]]
Admission = Callable[[asyncio.Event], AsyncContextManager[None]]


class SubmissionError(Exception):
    pass


class JobStopped(Exception):
    pass


def _processing_event(event: str, stage: str, code: str | None, *, attempt: int = 0) -> None:
    # These are internal categorical fields only. Never emit exception text,
    # names, links, file paths or job/owner identifiers.
    def field(value):
        return value if value and re.fullmatch(r"[a-z_][a-z_0-9]{0,39}", value) else "unknown"

    LOG.info("processing event=%s stage=%s code=%s attempt=%d", event, field(stage), field(code), attempt)


@dataclass(frozen=True)
class Limits:
    max_jobs: int = 6
    workers: int = 1
    disk_bytes: int = 512 * 1024 * 1024
    idle_seconds: float = 900
    result_seconds: float = 600
    delivery_wait_seconds: float = 600
    max_archive_bytes: int = DEFAULT_ARCHIVE_BYTES
    deliveries: int = 1

    def __post_init__(self):
        counts = ((self.max_jobs, 1, 16), (self.workers, 1, 2), (self.deliveries, 1, 2),
                  (self.disk_bytes, self.workers * SCRATCH_BYTES + 1, 2 * 1024**3),
                  (self.max_archive_bytes, 1, MAX_ARCHIVE_BYTES))
        if any(type(value) is not int or not low <= value <= high for value, low, high in counts):
            raise ValueError("Invalid job limits")
        if not (0 < self.idle_seconds <= 4 * 3600 and 0 < self.result_seconds <= 1800
                and 0 < self.delivery_wait_seconds <= 1800):
            raise ValueError("Invalid job or result lifetime")


@dataclass(frozen=True)
class ItemResult:
    name: str
    state: ResultState
    code: str | None = None
    filename: str | None = None
    bytes: int = 0
    format: str | None = None
    variant: str | None = None
    truncated: bool = False


@dataclass(frozen=True)
class JobResult:
    id: str
    target: Target
    status: str
    counts: Counter[str]
    code: str | None = None
    delivery: str | None = None
    item: ItemResult | None = None
    sent_parts: int = 0
    sent_items: int = 0
    video_max_bytes: int = 0
    total: int | None = None
    failures: tuple[str, ...] = ()
    name: str | None = None

    @property
    def items(self) -> tuple[ItemResult, ...]:
        """Detailed single-emote result. Sets retain only aggregate counts."""
        return (self.item,) if self.item is not None else ()


@dataclass(eq=False)
class Job:
    id: str
    owner: int
    chat: int
    target: Target
    directory: Path
    result: asyncio.Future
    created: float
    deadline: float = 0
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_converter: Event = field(default_factory=Event)
    processing_done: asyncio.Event = field(default_factory=asyncio.Event)
    status: str = "metadata"
    status_since: float = 0.0
    total: int | None = None
    name: str | None = None
    processed: int = 0
    counts: Counter[str] = field(default_factory=Counter)
    failures: list[str] = field(default_factory=list)
    item: ItemResult | None = None
    sent_parts: int = 0
    sent_items: int = 0
    planned_parts: int = 0
    planned_items: int = 0
    video_max_bytes: int = 0
    delivery_error: str | None = None
    delivery_state: str | None = None
    reason: str | None = None
    reserved: int = 0
    working: bool = False
    io_task: asyncio.Task | None = None
    pending: tuple[Emote, asyncio.Future] | None = None
    delivery_task: asyncio.Task | None = None
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None

    async def wait(self) -> JobResult:
        return await asyncio.shield(self.result)

    def can_cancel(self) -> bool:
        return not self.stopped.is_set() and (
            not self.processing_done.is_set() or
            (self.delivery_task is not None and not self.delivery_task.done())
        )


def _spool_usage(root: Path) -> int:
    """Account for previous runs without taking ownership of their directories."""
    usage = 0
    def linked(entry):
        return entry.is_symlink() or getattr(entry.lstat(), "st_file_attributes", 0) & 0x400

    pending = [entry for entry in root.iterdir() if re.fullmatch(r"run-[0-9a-f]{32}", entry.name)
               and not linked(entry) and entry.is_dir()]
    while pending:
        usage += 4096
        for entry in pending.pop().iterdir():
            if linked(entry):
                continue
            if entry.is_dir():
                pending.append(entry)
            else:
                usage += entry.stat().st_size + 4096
    return usage


async def blocking(call, /, *args, stop: Event | None = None, **kwargs):
    """Join a running thread before returning cancellation to its owner."""
    loop = asyncio.get_running_loop()
    # Keep the executor future outside the set of Tasks cancelled by loop
    # shutdown. Copy the admission context into the protected worker.
    task = loop.run_in_executor(None, copy_context().run, partial(call, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        if stop is not None:
            stop.set()
        await _drain(task)
        raise


async def _drain(task: asyncio.Future) -> None:
    """Wait across repeated cancellation and consume any background error."""
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue
        except Exception:
            break
    if not task.cancelled():
        task.exception()


def _result_name(index: int, name: str, format_: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", name[:80]).strip("_-")[:48] or "emote"
    return f"{index + 1:04}-{stem}.{format_}"


def _remove_confirmed(files) -> None:
    for file in files:
        file.path.unlink()


class Scheduler:
    def __init__(self, client, root: Path, limits: Limits | None = None, *,
                 convert_file=convert, options: Options | None = None, admission: Admission | None = None,
                 traffic=None):
        self.client = client
        self.root = Path(root)
        self.spool = Spool(self.root)
        self.limits = limits or Limits()
        self.options = options or Options()
        self.convert_file = convert_file
        self.admission = admission
        self.traffic = traffic
        self.run_directory: Path | None = None
        self._ready: deque[Job] = deque()
        self._disk_waiters: deque[Job] = deque()
        self._available = asyncio.Event()
        self._space_changed = asyncio.Event()
        self._jobs: dict[str, Job] = {}
        self._owners: dict[int, str] = {}
        self._workers: list[asyncio.Task] = []
        self._conversions = asyncio.Semaphore(self.limits.workers)
        self._deliveries = asyncio.Semaphore(self.limits.deliveries)
        self._reserved = self.limits.workers * SCRATCH_BYTES
        self._base_reserve = self._reserved
        self._closing: asyncio.Task | None = None
        self._storage_fault = False

    @property
    def reserved_bytes(self) -> int:
        return self._reserved

    def start(self) -> None:
        if self.run_directory is not None or self._closing is not None:
            raise RuntimeError("Scheduler is already started or closed")
        try:
            self.spool.acquire()
        except OSError as exc:
            raise SubmissionError("spool_unavailable") from exc
        try:
            self.spool.recover()
            self._base_reserve = self.limits.workers * SCRATCH_BYTES + _spool_usage(self.spool.root)
            self._reserved = self._base_reserve
            if self._base_reserve >= self.limits.disk_bytes:
                raise SubmissionError("disk_limit")
            self.run_directory = self.spool.create()
        except BaseException:
            self.spool.release()
            raise
        self._workers = [asyncio.create_task(self._worker()) for _ in range(self.limits.workers)]

    def submit(self, owner: int, chat: int, target: Target, *,
               notify: Notify | None = None, send: Send | None = None, finish: Finish | None = None) -> Job:
        if self.run_directory is None or self._closing is not None or self._storage_fault:
            raise SubmissionError("unavailable")
        if owner in self._owners:
            raise SubmissionError("owner_busy")
        if len(self._jobs) >= self.limits.max_jobs:
            raise SubmissionError("queue_full")
        if self.traffic is not None and not self.traffic.allows_start(owner):
            raise SubmissionError("rapid_cancel_limit")
        loop = asyncio.get_running_loop()
        job_id = uuid4().hex
        directory = self.run_directory / job_id
        try:
            directory.mkdir(mode=0o700)
        except OSError as exc:
            raise SubmissionError("storage_error") from exc
        job = Job(job_id, owner, chat, target, directory, loop.create_future(), loop.time())
        self._jobs[job.id] = job
        self._owners[owner] = job.id
        self._progress(job)
        job.task = asyncio.create_task(self._run(job, notify, send, finish))
        return job

    def cancel(self, job_id: str, owner: int, chat: int) -> bool:
        job = self._jobs.get(job_id)
        if (job is None or job.owner != owner or job.chat != chat
                or not job.can_cancel()):
            return False
        if self.traffic is not None:
            self.traffic.cancelled(owner, asyncio.get_running_loop().time() - job.created)
        self._stop(job, "cancelled")
        return True

    def _progress(self, job: Job) -> None:
        if job.processing_done.is_set() or job.stopped.is_set():
            return
        loop = asyncio.get_running_loop()
        if job.timer is not None:
            job.timer.cancel()
        job.deadline = loop.time() + self.limits.idle_seconds
        job.timer = loop.call_at(job.deadline, self._stop, job, "idle_timeout")

    def _stop(self, job: Job, reason: str) -> None:
        if job.stopped.is_set() or (job.processing_done.is_set() and reason != "cancelled"):
            return
        job.reason = reason
        if reason == "idle_timeout":
            _processing_event("stopped", "job_progress", reason)
        job.cancel_converter.set()
        job.stopped.set()
        job.changed.set()
        if job.io_task is not None:
            job.io_task.cancel()
        if job in self._ready:
            self._ready.remove(job)
            _, result = job.pending
            job.pending = None
            result.set_result(None)

    async def _interruptible(self, job: Job, call, /, *args):
        if job.stopped.is_set():
            raise JobStopped
        task = asyncio.ensure_future(call(*args))
        job.io_task = task
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if not task.done() and not job.stopped.is_set():
                task.cancel()
            await _drain(task)
            if job.stopped.is_set():
                raise JobStopped from None
            raise
        finally:
            job.io_task = None

    def _set_status(self, job: Job, status: str) -> None:
        if job.status != status:
            job.status = status
            job.status_since = asyncio.get_running_loop().time()
        job.changed.set()

    async def _watch(self, job: Job, notify: Notify) -> None:
        loop = asyncio.get_running_loop()
        last_notice = float("-inf")
        showed_wait = False
        showed_stop = False
        while True:
            job.changed.clear()
            now = loop.time()
            wait_since = job.status_since + RESOURCE_WAIT_NOTICE_SECONDS
            resource_wait = job.status in {"waiting_conversion", "waiting_disk"} and not job.stopped.is_set()
            waiting = resource_wait and wait_since <= now
            stopped = job.stopped.is_set()
            if now >= last_notice + 4 or waiting != showed_wait or stopped != showed_stop:
                try:
                    async with asyncio.timeout(4):
                        await notify(job)
                except Exception as exc:
                    LOG.info("Job progress unavailable (%s)", type(exc).__name__)
                last_notice, showed_wait, showed_stop = now, waiting, stopped
                if job.changed.is_set():
                    continue
                delay_until = wait_since if resource_wait and not waiting else None
            else:
                delay_until = last_notice + 4
            try:
                async with asyncio.timeout_at(delay_until):
                    await job.changed.wait()
            except TimeoutError:
                pass

    async def _reserve(self, job: Job, archives: bool) -> None:
        if job.target.kind == "emote" or not archives:
            amount = max(STATIC_BYTES, self.options.video_budget) + FILE_OVERHEAD
        else:
            media = max(STATIC_BYTES, self.options.video_budget)
            # At most one sending part and one part being collected. Each
            # part has an independent ZIP bound, even with short manifests.
            files = min(job.total, 2 * PART_ITEMS)
            members = min(job.total, PART_ITEMS)
            archive = min(self.limits.max_archive_bytes, members * (media + 512) + FILE_OVERHEAD)
            amount = files * (media + FILE_OVERHEAD) + archive + FILE_OVERHEAD
        if amount + self._base_reserve > self.limits.disk_bytes:
            raise SubmissionError("disk_limit")
        self._disk_waiters.append(job)
        try:
            while (self._disk_waiters[0] is not job or amount + self._reserved > self.limits.disk_bytes):
                self._set_status(job, "waiting_disk")
                self._space_changed.clear()
                await self._space_changed.wait()
            self._reserved += amount
            job.reserved = amount
        finally:
            self._disk_waiters.remove(job)
            self._space_changed.set()

    async def _run(self, job: Job, notify: Notify | None, send: Send | None, finish: Finish | None) -> None:
        watcher = asyncio.create_task(self._watch(job, notify)) if notify is not None else None
        batch = Batch(job.target.id, 1, self.limits.max_archive_bytes)
        try:
            try:
                await self._consume(job, send, batch)
            except JobStopped:
                pass
            except (SevenTVError, SubmissionError) as exc:
                job.reason = str(exc)
                _processing_event("failure", job.status, job.reason)
            except Exception:
                _processing_event("failure", job.status, "processing_error")
                job.reason = "processing_error"
            job.processing_done.set()
            if job.timer is not None:
                job.timer.cancel()
            self._set_status(job, "complete")
            if self._closing is None and send is not None:
                if batch.files and not job.delivery_error:
                    await self._flush(job, batch, send, final=True)
                if job.delivery_task is not None:
                    await asyncio.shield(job.delivery_task)
        finally:
            if job.pending is not None:
                self._stop(job, "shutdown")
                if job.pending is not None:
                    await _drain(job.pending[1])
            if job.timer is not None:
                job.timer.cancel()
            for task in (job.delivery_task, watcher):
                if task is not None:
                    task.cancel()
                    await _drain(task)
            cleanup = asyncio.create_task(blocking(shutil.rmtree, job.directory))
            await _drain(cleanup)
            try:
                cleanup.result()
            except OSError:
                self._fail_storage()
                job.delivery_error = job.delivery_error or "storage_error"
            else:
                self._reserved -= job.reserved
            self._owners.pop(job.owner, None)
            self._space_changed.set()
            result = self._result(job)
            try:
                if finish is not None and self._closing is None:
                    async with asyncio.timeout(4):
                        await finish(result)
            except Exception as exc:
                LOG.info("Job summary unavailable (%s)", type(exc).__name__)
            finally:
                self._jobs.pop(job.id, None)
                if not job.result.done():
                    job.result.set_result(result)

    async def _consume(self, job: Job, send: Send | None, batch: Batch) -> None:
        async with aclosing(self.client.pages(job.target)) as pages:
            while not job.stopped.is_set() and job.reason is None:
                self._set_status(job, "metadata")
                page = await self._interruptible(job, anext, pages, None)
                if page is None:
                    return
                job.total = page.total
                if job.name is None:
                    job.name = page.name
                if job.total == 0:
                    return
                if not job.reserved:
                    await self._interruptible(job, self._reserve, job, send is not None)
                    self._progress(job)
                for item in page.items:
                    if job.stopped.is_set() or job.reason:
                        return
                    outcome = await self._schedule(job, item)
                    if outcome is None:
                        return
                    job.counts[outcome.state] += 1
                    job.processed += 1
                    self._progress(job)
                    job.changed.set()
                    if job.target.kind == "emote":
                        job.item = outcome
                    if outcome.state == "failed":
                        description = failure_line(job.processed, outcome.name, outcome.code)
                        batch.skip(description)
                        if len(job.failures) < FAILURE_SAMPLE_LIMIT:
                            job.failures.append(description)
                    if outcome.state == "success":
                        await self._record_file(job, batch, outcome, send)
                if job.processed == job.total:
                    return

    async def _record_file(self, job: Job, batch: Batch, item: ItemResult, send: Send | None) -> None:
        file = DeliveryFile(job.directory / item.filename, item.filename, item.bytes)
        if send is None:
            file.path.unlink()
            return
        if job.target.kind == "emote":
            if self._closing is None:
                job.delivery_task = asyncio.create_task(self._upload(job, send, file, None, item.truncated))
            return
        if not batch.add(file, item.truncated):
            await self._flush(job, batch, send)
            if job.delivery_error or self._closing is not None:
                return
            if not batch.add(file, item.truncated):
                job.delivery_error = "archive_limit"
                self._stop(job, "archive_limit")
                return
        if batch.full():
            await self._flush(job, batch, send, final=job.processed == job.total)

    async def _flush(self, job: Job, batch: Batch, send: Send, *, final=False) -> None:
        if not batch.files:
            return
        if job.delivery_task is not None and not job.delivery_task.done():
            if not job.processing_done.is_set():
                self._set_status(job, "delivery_backpressure")
                # This wait already has independent finite queue and send
                # deadlines. No conversion can start until the buffer drains.
                if job.timer is not None:
                    job.timer.cancel()
            await asyncio.shield(job.delivery_task)
            self._progress(job)
        if job.delivery_error or self._closing is not None:
            return
        part = batch.take()
        job.planned_parts += 1
        job.planned_items += len(part.files)
        name = archive_name(job.name, job.target.id, None if final and part.index == 1 else part.index)
        job.delivery_task = asyncio.create_task(self._upload(job, send, None, part, False, archive_filename=name))

    async def _upload(self, job: Job, send: Send, file: DeliveryFile | None,
                      part: Batch | None, truncated: bool, *, archive_filename=None) -> None:
        acquired = False
        archive = None
        sources = part.files if part is not None else (file,)
        error = None
        try:
            job.delivery_state = "waiting_delivery"
            job.changed.set()
            async with asyncio.timeout(self.limits.delivery_wait_seconds):
                await self._deliveries.acquire()
                acquired = True
            job.delivery_state = "sending"
            job.changed.set()
            async with asyncio.timeout(self.limits.result_seconds):
                if part is not None:
                    stop = Event()
                    archive = await blocking(part.write, job.directory, stop, filename=archive_filename, stop=stop)
                await send(archive or file, part.index if part is not None else None, truncated)
        except DeliveryLimit:
            error = "archive_limit"
        except TimeoutError:
            error = "expired"
        except asyncio.CancelledError:
            error = "shutdown"
            raise
        except Exception as exc:
            LOG.info("Job delivery failed (%s)", type(exc).__name__)
            error = "delivery_error"
        else:
            job.sent_parts += 1
            job.sent_items += len(sources)
            job.video_max_bytes = max(job.video_max_bytes,
                                      max((f.size for f in sources if f.name.endswith(".webm")), default=0))
            self._progress(job)
            try:
                await blocking(_remove_confirmed, sources)
            except OSError:
                error = "storage_error"
                self._fail_storage()
        finally:
            if archive is not None:
                try:
                    archive.path.unlink(missing_ok=True)
                except OSError:
                    error = "storage_error"
                    self._fail_storage()
            if acquired:
                self._deliveries.release()
            if error is not None:
                job.delivery_error = error
                self._stop(job, error)
            job.delivery_state = None
            job.changed.set()

    async def _schedule(self, job: Job, item: Emote) -> ItemResult | None:
        future = asyncio.get_running_loop().create_future()
        job.pending = item, future
        self._set_status(job, "queued")
        self._ready.append(job)
        self._available.set()
        return await asyncio.shield(future)

    @staticmethod
    def _result(job: Job) -> JobResult:
        status = ("cancelled" if job.reason in {"cancelled", "idle_timeout", "shutdown"} else
                  "failed" if job.reason or job.delivery_error else "finished")
        delivery = ("partial" if job.delivery_error and job.sent_parts else job.delivery_error
                    or ("sent" if job.sent_parts else "no_files"))
        counts = job.counts.copy()
        counts["unprocessed"] = max(0, (job.total or 0) - job.processed)
        return JobResult(job.id, job.target, status, counts, job.reason or job.delivery_error,
                         delivery, job.item, job.sent_parts, job.sent_items, job.video_max_bytes, job.total,
                         tuple(job.failures), job.name)

    async def _worker(self) -> None:
        while True:
            if not self._ready:
                if self._closing is not None:
                    return
                self._available.clear()
                await self._available.wait()
                continue
            job = self._ready.popleft()
            item, future = job.pending
            job.working = True
            try:
                outcome = await self._process_item(job, job.processed, item)
            except asyncio.CancelledError:
                self._stop(job, "shutdown")
                future.set_result(ItemResult(item.name, "cancelled"))
                raise
            except JobStopped:
                outcome = ItemResult(item.name, "cancelled")
            except (SevenTVError, ConversionError) as exc:
                _processing_event("failure", getattr(exc, "stage", None) or "job_item", exc.code)
                outcome = ItemResult(item.name, "cancelled" if job.stopped.is_set() else "failed", exc.code)
            except Exception:
                _processing_event("failure", "job_item", "processing_error")
                outcome = ItemResult(item.name, "failed", "processing_error")
            finally:
                job.working = False
                job.pending = None
            future.set_result(outcome)

    @asynccontextmanager
    async def _conversion_slot(self, job: Job):
        # Waiting here must observe job.stopped. Only actual conversion holds
        # this slot; metadata, download and output handling are outside it.
        while not job.stopped.is_set():
            try:
                async with asyncio.timeout(0.1):
                    await self._conversions.acquire()
                break
            except TimeoutError:
                continue
        else:
            raise JobStopped
        try:
            self._check_conversion(job)
            if self.admission is None:
                yield
            else:
                async with self.admission(job.stopped):
                    self._check_conversion(job)
                    yield
        except (JobStopped, ConversionError):
            if job.stopped.is_set() and self.admission is not None:
                LOG.info("conversion stopped reason=%s", job.reason)
            raise
        finally:
            self._conversions.release()

    def _check_conversion(self, job: Job) -> None:
        if self._closing is not None:
            self._stop(job, "shutdown")
        elif asyncio.get_running_loop().time() >= job.deadline:
            self._stop(job, "idle_timeout")
        elif (self._storage_fault or not 0 < job.reserved <= self._reserved - self._base_reserve
              or self._reserved > self.limits.disk_bytes):
            self._stop(job, "storage_error")
        if job.stopped.is_set() or not job.working or self._jobs.get(job.id) is not job:
            raise JobStopped

    async def _process_item(self, job: Job, index: int, item: Emote) -> ItemResult:
        if item.error or not item.variants:
            code = item.error or "no_source"
            _processing_event("failure", "source_selection", code)
            return ItemResult(item.name, "failed", code)
        last_error = "no_source"
        scratch = TemporaryDirectory(prefix="item-", dir=job.directory)
        try:
            work = Path(scratch.name)
            for attempt, variant in enumerate(item.variants[:2], 1):
                self._set_status(job, "downloading")
                source = work / "source"
                stage = "cdn_download"
                try:
                    await self._interruptible(job, self.client.download, item, variant, source)
                    self._set_status(job, "waiting_conversion")
                    stage = "slot_admission"
                    async with self._conversion_slot(job):
                        self._set_status(job, "converting")
                        stage = "conversion"
                        converted = await blocking(self.convert_file, source, work, self.options,
                                                   cancel=job.cancel_converter, stop=job.cancel_converter)
                    if getattr(converted, "stop_reason", None) in {"refinement_timeout", "refinement_invalid"}:
                        refinement = converted.attempts[-1]
                        _processing_event("validated_fallback", refinement.stage or "conversion",
                                          refinement.code, attempt=attempt)
                    stage = "output_validation"
                    format_ = converted.format
                    size = converted.path.stat().st_size
                    video = format_ == "webm"
                    maximum = self.options.video_budget if video else STATIC_BYTES
                    if (format_ not in ("webp", "png", "webm") or (item.animated is not None and video != item.animated)
                            or converted.validation != "local" or not 0 < size <= maximum):
                        converted.path.unlink()
                        last_error = "unexpected_output"
                        _processing_event("failure", stage, last_error, attempt=attempt)
                        continue
                    filename = _result_name(index, item.name, format_)
                    stage = "publish_result"
                    converted.path.replace(job.directory / filename)
                    return ItemResult(item.name, "success", filename=filename, bytes=size,
                                      format=format_, variant=variant.name, truncated=converted.truncated)
                except SevenTVError as exc:
                    last_error = exc.code
                    _processing_event("failure", stage, exc.code, attempt=attempt)
                    if exc.code not in {"not_found", "response_limit", "invalid_media", "incomplete_body"}:
                        break
                except ConversionError as exc:
                    if job.stopped.is_set() or exc.code == "cancelled":
                        raise JobStopped from None
                    last_error = exc.code
                    _processing_event("failure", exc.stage or stage, exc.code, attempt=attempt)
                    if exc.code == "resource_unavailable":
                        job.reason = exc.code
                    if exc.code not in {"input_limit", "invalid_input", "decode_failed", "budget_exhausted"}:
                        break
                except OSError:
                    _processing_event("failure", stage, "io_error", attempt=attempt)
                    return ItemResult(item.name, "failed", "io_error")
                finally:
                    source.unlink(missing_ok=True)
            return ItemResult(item.name, "failed", last_error)
        finally:
            try:
                await blocking(scratch.cleanup)
            except OSError:
                self._fail_storage()

    def _fail_storage(self) -> None:
        self._storage_fault = True
        for job in self._jobs.values():
            self._stop(job, "storage_error")

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
        try:
            await asyncio.shield(self._closing)
        except asyncio.CancelledError:
            await _drain(self._closing)
            raise

    async def _shutdown(self) -> None:
        jobs = list(self._jobs.values())
        for job in jobs:
            self._stop(job, "shutdown")
            if job.delivery_task is not None:
                job.delivery_task.cancel()
        self._available.set()
        try:
            await asyncio.gather(*(job.task for job in jobs), *self._workers, return_exceptions=True)
            if self.run_directory is not None:
                try:
                    await blocking(self.spool.finish, self.run_directory)
                except OSError:
                    LOG.warning("The 7TG spool contains unreleased files")
        finally:
            try:
                await self.client.close()
            finally:
                self.spool.release()

"""An in-memory, round-robin scheduler for local emoji processing."""

import asyncio
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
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
from jobs.spool import Spool
from seven_tv.api import Emote, SevenTVError, Target

LOG = logging.getLogger(__name__)
SCRATCH_BYTES = 32 * 1024 * 1024
STATIC_BYTES = 64 * 1024
MAX_ARCHIVE_BYTES = 49_000_000
DEFAULT_ARCHIVE_BYTES = MAX_ARCHIVE_BYTES
RESOURCE_WAIT_NOTICE_SECONDS = 5
ResultState = Literal["success", "failed", "cancelled", "unprocessed"]
Notify = Callable[["Job"], Awaitable[None]]
Deliver = Callable[["JobResult", Path], Awaitable[str | None]]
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
    job_seconds: float = 3600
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
        if not (0 < self.job_seconds <= 4 * 3600 and 0 < self.result_seconds <= 1800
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
    items: tuple[ItemResult, ...]
    code: str | None = None
    delivery: str | None = None

    @property
    def counts(self) -> Counter[str]:
        return Counter(item.state for item in self.items)


@dataclass(eq=False)
class Job:
    id: str
    owner: int
    chat: int
    target: Target
    directory: Path
    result: asyncio.Future
    deadline: float
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    stopped: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_converter: Event = field(default_factory=Event)
    processing_done: asyncio.Event = field(default_factory=asyncio.Event)
    status: str = "metadata"
    status_since: float = 0.0
    items: tuple[Emote, ...] = ()
    outcomes: list[ItemResult] = field(default_factory=list)
    reason: str | None = None
    reserved: int = 0
    working: bool = False
    io_task: asyncio.Task | None = None
    delivery_task: asyncio.Task | None = None
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None

    async def wait(self) -> JobResult:
        return await asyncio.shield(self.result)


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
               notify: Notify | None = None, deliver: Deliver | None = None, delivery_grace: float = 0) -> Job:
        if not 0 <= delivery_grace <= 5:
            raise ValueError("Invalid delivery grace")
        if self.run_directory is None or self._closing is not None or self._storage_fault:
            raise SubmissionError("unavailable")
        if owner in self._owners:
            raise SubmissionError("owner_busy")
        if len(self._jobs) >= self.limits.max_jobs:
            raise SubmissionError("queue_full")
        if self.traffic is not None:
            active_sets = sum(job.target.kind == "set" for job in self._jobs.values())
            rejection = self.traffic.submit(owner, target, active_sets)
            if rejection is not None:
                raise SubmissionError(rejection)
        loop = asyncio.get_running_loop()
        job_id = uuid4().hex
        directory = self.run_directory / job_id
        try:
            directory.mkdir(mode=0o700)
        except OSError as exc:
            raise SubmissionError("storage_error") from exc
        deadline = loop.time() + self.limits.job_seconds
        job = Job(job_id, owner, chat, target, directory, loop.create_future(), deadline)
        self._jobs[job.id] = job
        self._owners[owner] = job.id
        job.timer = loop.call_at(deadline, self._stop, job, "deadline")
        job.task = asyncio.create_task(self._run(job, notify, deliver, delivery_grace))
        return job

    def cancel(self, job_id: str, owner: int, chat: int) -> bool:
        job = self._jobs.get(job_id)
        if (job is None or job.owner != owner or job.chat != chat
                or job.processing_done.is_set() or job.stopped.is_set()):
            return False
        self._stop(job, "cancelled")
        return True

    def _stop(self, job: Job, reason: str) -> None:
        if job.processing_done.is_set() or job.stopped.is_set():
            return
        job.reason = reason
        if reason == "deadline":
            _processing_event("stopped", "job_deadline", "deadline")
        job.cancel_converter.set()
        job.stopped.set()
        job.changed.set()
        if job.io_task is not None:
            job.io_task.cancel()
        if job in self._ready:
            self._ready.remove(job)
            self._done(job)

    async def _interruptible(self, job: Job, call, /, *args):
        if job.stopped.is_set():
            raise JobStopped
        task = asyncio.create_task(call(*args))
        job.io_task = task
        try:
            return await task
        except asyncio.CancelledError:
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
        while not job.processing_done.is_set():
            job.changed.clear()
            notice_at = job.status_since + RESOURCE_WAIT_NOTICE_SECONDS
            short_wait = job.status == "waiting_conversion" and notice_at > loop.time()
            try:
                async with asyncio.timeout(4):
                    await notify(job)
            except Exception as exc:
                LOG.info("Job progress unavailable (%s)", type(exc).__name__)
            try:
                async with asyncio.timeout_at(notice_at if short_wait else None):
                    await job.changed.wait()
            except TimeoutError:
                # A slot wait can become visible without any other state change.
                continue
            await asyncio.sleep(4)

    async def _reserve(self, job: Job) -> None:
        usable = [item for item in job.items if item.error is None and item.variants]
        # A whole-job reservation lets every admitted conversion finish even
        # when all other jobs retain their results until delivery.
        results = sum((self.options.video_budget if item.animated else STATIC_BYTES) + 4096 for item in usable)
        if job.target.kind == "set" and usable:
            # Delivery builds one independent ZIP at a time, alongside the
            # remaining originals. Charge its full ceiling once per job.
            results += self.limits.max_archive_bytes + 4096
        if results + self._base_reserve > self.limits.disk_bytes:
            raise SubmissionError("disk_limit")
        self._disk_waiters.append(job)
        try:
            while (self._disk_waiters[0] is not job
                   or results + self._reserved > self.limits.disk_bytes):
                self._set_status(job, "waiting_disk")
                self._space_changed.clear()
                await self._space_changed.wait()
            self._reserved += results
            job.reserved = results
        finally:
            self._disk_waiters.remove(job)
            self._space_changed.set()

    async def _run(self, job: Job, notify: Notify | None, deliver: Deliver | None, grace: float) -> None:
        watcher = asyncio.create_task(self._watch(job, notify)) if notify is not None else None
        delivery_status = None
        stage = "metadata"
        try:
            try:
                job.items = await self._interruptible(job, self.client.fetch, job.target)
                if job.items:
                    stage = "disk_reservation"
                    await self._interruptible(job, self._reserve, job)
                    if job.stopped.is_set():
                        raise JobStopped
                    self._enqueue(job)
                    await job.processing_done.wait()
            except JobStopped:
                pass
            except asyncio.CancelledError:
                self._stop(job, "shutdown")
                while job.working and not job.processing_done.is_set():
                    try:
                        await job.processing_done.wait()
                    except asyncio.CancelledError:
                        continue
                raise
            except (SevenTVError, SubmissionError) as exc:
                job.reason = str(exc)
                _processing_event("failure", stage, job.reason)
            except Exception:
                _processing_event("failure", stage, "processing_error")
                job.reason = "processing_error"
            finally:
                self._done(job)
                if job.timer is not None:
                    job.timer.cancel()
                if watcher is not None:
                    watcher.cancel()
                    await asyncio.gather(watcher, return_exceptions=True)
            result = self._result(job)
            if deliver is not None and self._closing is None:
                job.delivery_task = asyncio.create_task(self._deliver(deliver, result, job, notify, grace))
                try:
                    delivery_status = await job.delivery_task
                except asyncio.CancelledError:
                    if self._closing is None:
                        raise
                    delivery_status = "shutdown"
                finally:
                    job.delivery_task = None
        finally:
            try:
                await blocking(shutil.rmtree, job.directory)
            except OSError:
                # Preserve the disk charge. Prevent reuse of a worker scratch
                # allowance if an uncollected directory still occupies it.
                self._fail_storage()
                delivery_status = delivery_status or "storage_error"
            else:
                self._reserved -= job.reserved
            self._jobs.pop(job.id, None)
            self._owners.pop(job.owner, None)
            self._space_changed.set()
            if not job.result.done():
                job.result.set_result(self._result(job, delivery_status))

    async def _deliver(self, deliver: Deliver, result: JobResult, job: Job, notify: Notify | None, grace: float) -> str:
        acquired = False

        async def status(state):
            self._set_status(job, state)
            if notify is not None:
                try:
                    async with asyncio.timeout(4):
                        await notify(job)
                except Exception:
                    pass

        try:
            async with asyncio.timeout(self.limits.delivery_wait_seconds):
                if self._deliveries.locked():
                    await status("waiting_delivery")
                await self._deliveries.acquire()
                acquired = True
            async with asyncio.timeout(self.limits.result_seconds + grace):
                return (await deliver(result, job.directory)) or "sent"
        except TimeoutError:
            await status("delivery_expired")
            return "expired"
        except Exception as exc:
            LOG.info("Job delivery failed (%s)", type(exc).__name__)
            return "delivery_error"
        finally:
            if acquired:
                self._deliveries.release()

    def _enqueue(self, job: Job) -> None:
        self._set_status(job, "queued")
        self._ready.append(job)
        self._available.set()

    def _done(self, job: Job) -> None:
        if job.processing_done.is_set():
            return
        job.outcomes.extend(ItemResult(item.name, "unprocessed") for item in job.items[len(job.outcomes):])
        self._set_status(job, "complete")
        job.processing_done.set()

    @staticmethod
    def _result(job: Job, delivery: str | None = None) -> JobResult:
        status = "cancelled" if job.stopped.is_set() else "failed" if job.reason else "finished"
        return JobResult(job.id, job.target, status, tuple(job.outcomes), job.reason, delivery)

    async def _worker(self) -> None:
        while True:
            if not self._ready:
                if self._closing is not None:
                    return
                self._available.clear()
                await self._available.wait()
                continue
            job = self._ready.popleft()
            job.working = True
            index = len(job.outcomes)
            item = job.items[index]
            try:
                outcome = await self._process_item(job, index, item)
            except asyncio.CancelledError:
                self._stop(job, "shutdown")
                job.outcomes.append(ItemResult(item.name, "cancelled"))
                job.working = False
                self._done(job)
                raise
            except JobStopped:
                outcome = ItemResult(item.name, "cancelled")
            except (SevenTVError, ConversionError) as exc:
                _processing_event("failure", getattr(exc, "stage", None) or "job_item", exc.code)
                outcome = ItemResult(item.name, "cancelled" if job.stopped.is_set() else "failed", exc.code)
            except Exception:
                _processing_event("failure", "job_item", "processing_error")
                outcome = ItemResult(item.name, "failed", "processing_error")
            job.outcomes.append(outcome)
            job.working = False
            if job.stopped.is_set() or job.reason or len(job.outcomes) == len(job.items):
                self._done(job)
            else:
                self._enqueue(job)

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
            self._stop(job, "deadline")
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
                    maximum = self.options.video_budget if item.animated else STATIC_BYTES
                    if (format_ not in ("webp", "png", "webm") or (format_ == "webm") != item.animated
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

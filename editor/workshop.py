"""Prepare editor items through the regular scheduler, with bounded local sessions."""
import asyncio
from base64 import b64encode
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic
from uuid import uuid4

from converter.core import ConversionError, convert
from jobs.scheduler import Job, Limits, Scheduler, blocking
from seven_tv.api import Emote, ID, Page, SevenTV, SevenTVError, Target, Variant

from .catalog import EditorSevenTV, MAX_ITEMS, metadata
from .validation import STATIC_LIMIT, validate

SESSION_IDLE = 900
KEY = re.compile("[0-9a-f]{32}")
LOCAL_ITEM = Emote(None, "item", None, (Variant("upload", "png", 0, 0, 0, 0),))


class PreparationError(ValueError):
    pass


@dataclass
class DraftRun:
    sources: list[Emote | None]
    touched: float
    owner: int | None = None
    job: Job | None = None
    cancelled: bool = False
    complete: int = 0
    reused: int = 0


@dataclass(frozen=True)
class Unchanged:
    path: Path
    format: str
    validation: str = "local"
    truncated: bool = False


@dataclass
class Input:
    item: Emote
    raw: bytes | None
    unchanged: bool = False
    verify_only: bool = False


class SchedulerInputs:
    def __init__(self, remote):
        self.remote = remote
        self.current: Input | None = None

    async def pages(self, target):
        yield Page(1, (self.current.item,))

    async def close(self):
        await self.remote.close()

    async def download(self, item, variant, destination):
        current = self.current
        if current.raw is not None:
            await blocking(destination.write_bytes, current.raw)
        else:
            await self.remote.download(item, variant, destination)

    def prepare(self, source, work, options, *, cancel):
        started = monotonic()
        if source.stat().st_size <= STATIC_LIMIT:
            result = validate(source.read_bytes(), options.ffmpeg, options.ffprobe, cancel=cancel,
                              seconds=min(8, options.timeout_seconds))
            if cancel.is_set():
                raise ConversionError("cancelled", "Preparation cancelled.")
            if result["ready"] and (result["format"] != "webm" or source.stat().st_size <= options.video_budget):
                self.current.unchanged = True
                return Unchanged(source, result["format"])
        if self.current.verify_only:
            raise ConversionError("invalid_media", "Prepared file requires conversion.")
        remaining = options.timeout_seconds - (monotonic() - started)
        if remaining <= 0:
            raise ConversionError("timeout", "Preparation exceeded the media deadline.")
        return convert(source, work, replace(options, timeout_seconds=remaining), cancel=cancel)


def recipe(options):
    binaries = []
    for tool in (options.ffmpeg, options.ffprobe):
        found = shutil.which(tool)
        if found:
            info = Path(found).stat()
            binaries.append((found, info.st_size, info.st_mtime_ns))
        else:
            binaries.append((tool, None, None))
    root = Path(__file__).resolve().parents[1]
    modules = [root / "editor/validation.py", Path(__file__)]
    modules.extend(root / "converter" / file for file in ("core.py", "_vp9.py", "_render.py", "_timing.py", "_process.py"))
    state = [asdict(options), binaries, [sha256(file.read_bytes()).hexdigest() for file in modules]]
    return sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


class Workshop:
    """One input at a time. Browser-owned result storage avoids a second server spool."""

    def __init__(self, options, admission, *, catalog_factory=EditorSevenTV, remote_factory=SevenTV):
        self.options = options
        self.admission = admission
        self.catalog_factory = catalog_factory
        self.remote_factory = remote_factory
        self.recipe = recipe(options)
        self.runs: dict[str, DraftRun] = {}
        self.active: str | None = None
        self.closing = False
        self.loop = asyncio.new_event_loop()
        self.thread = Thread(target=self.loop.run_forever, name="7tg-editor-preparation", daemon=True)
        self.temp = TemporaryDirectory(prefix="7tg-editor-spool-")
        self.thread.start()
        try:
            self.call(self._boot())
        except BaseException:
            self._stop()
            raise

    def call(self, operation):
        return asyncio.run_coroutine_threadsafe(operation, self.loop).result()

    async def _boot(self):
        self.remote = self.remote_factory()
        self.inputs = SchedulerInputs(self.remote)
        self.scheduler = Scheduler(self.inputs, Path(self.temp.name), Limits(),
                                   convert_file=self.inputs.prepare, options=self.options, admission=self.admission)
        try:
            self.scheduler.start()
        except BaseException:
            await self.remote.close()
            raise

    async def start(self, payload, owner=None):
        self.prune()
        if self.closing or len(self.runs) >= 6:
            raise PreparationError("busy")
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise PreparationError("plan")
        entries = payload["items"]
        if not 0 < len(entries) <= MAX_ITEMS:
            raise PreparationError("plan")
        snapshots = {}
        sources = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise PreparationError("plan")
            if entry.get("kind") == "local":
                sources.append(None)
                continue
            set_id, key = entry.get("setId"), entry.get("key")
            if (entry.get("kind") != "7tv" or not isinstance(set_id, str) or not ID.fullmatch(set_id)
                    or not isinstance(key, str) or not KEY.fullmatch(key)):
                raise PreparationError("plan")
            if set_id not in snapshots:
                if len(snapshots) >= 12:
                    raise PreparationError("plan")
                raw = {}
                snapshot = await metadata("https://7tv.app/emote-sets/" + set_id, self.catalog_factory(), sources=raw)
                snapshots[set_id] = snapshot, raw
            snapshot, raw = snapshots[set_id]
            if snapshot["version"] != entry.get("version") or snapshot["fingerprint"] != entry.get("fingerprint"):
                raise PreparationError("set_changed")
            if key not in raw:
                raise PreparationError("plan")
            sources.append(raw[key])
        self.prune()
        if self.closing or len(self.runs) >= 6:
            raise PreparationError("busy")
        token = uuid4().hex
        self.runs[token] = DraftRun(sources, monotonic(), owner)
        return {"token": token, "recipe": self.recipe, "total": len(sources)}

    def prune(self):
        cutoff = monotonic() - SESSION_IDLE
        self.runs = {key: run for key, run in self.runs.items() if run.job is not None or run.touched > cutoff}

    def find(self, token, owner):
        self.prune()
        if token not in self.runs or self.runs[token].owner != owner:
            raise PreparationError("expired")
        run = self.runs[token]
        run.touched = monotonic()
        return run

    async def status(self, token, owner=None):
        run = self.find(token, owner)
        return {"phase": run.job.status if run.job else "idle", "cancelled": run.cancelled,
                "complete": run.complete, "reused": run.reused}

    async def cancel(self, token, owner=None):
        run = self.find(token, owner)
        run.cancelled = True
        if run.job is not None:
            self.scheduler.cancel(run.job.id, 0, 0)
        return await self.status(token, owner)

    async def finish(self, token, owner=None):
        run = self.find(token, owner)
        if run.job is not None:
            raise PreparationError("busy")
        self.runs.pop(token, None)
        return {"closed": True}

    async def is_local(self, token, index, owner=None):
        run = self.find(token, owner)
        if not 0 <= index < len(run.sources):
            raise PreparationError("plan")
        return run.sources[index] is None

    async def item(self, token, index, raw, owner=None, *, verify_only=False):
        run = self.find(token, owner)
        if run.cancelled or self.closing:
            raise PreparationError("cancelled")
        if self.active is not None:
            raise PreparationError("busy")
        if not 0 <= index < len(run.sources):
            raise PreparationError("plan")
        source = run.sources[index]
        if (source is None) != (raw is not None):
            raise PreparationError("plan")
        if raw is not None and not 0 < len(raw) <= self.options.max_input_bytes:
            raise PreparationError("size")
        if source is not None and source.error:
            return {"ready": False, "reason": source.error}
        submission = Input(LOCAL_ITEM if source is None else source, raw, verify_only=verify_only)
        output = None

        async def capture(file, part, truncated):
            nonlocal output
            output = await blocking(file.path.read_bytes)

        self.active = token
        self.inputs.current = submission
        try:
            target = Target("emote", uuid4().hex[:24])
            run.job = self.scheduler.submit(0, 0, target, send=capture)
            result = await run.job.wait()
            if run.cancelled:
                raise PreparationError("cancelled")
            item = result.item
            if item is None or item.state != "success" or output is None:
                return {"ready": False, "reason": result.code or (item.code if item else None) or "invalid_media"}
            run.complete += 1
            run.reused += int(submission.unchanged)
            return {"ready": True, "bytes": b64encode(output).decode("ascii"), "format": item.format,
                    "sha256": sha256(output).hexdigest(), "size": len(output), "unchanged": submission.unchanged,
                    "truncated": item.truncated}
        finally:
            run.job = None
            run.touched = monotonic()
            self.inputs.current = None
            self.active = None

    async def verify(self, raw, fmt):
        token = (await self.start({"items": [{"kind": "local"}]}))["token"]
        try:
            result = await self.item(token, 0, raw, verify_only=True)
            return result["ready"] and result["format"] == fmt
        finally:
            await self.finish(token)

    async def _close(self):
        self.closing = True
        await self.scheduler.close()

    def _stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()
        self.loop.close()
        self.temp.cleanup()

    def close(self):
        try:
            self.call(self._close())
        finally:
            self._stop()

"""Linux admission for one conversion under the shared Oracle flock."""

import asyncio
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import dataclass
import errno
import logging
import os
from pathlib import Path
from random import uniform
import re
import stat
import sys
from time import monotonic

from converter._process import ConversionError, media_slot_fd

LOCK_PATH = Path("/run/tcd-7tg/resource.lock")
LOCK_GROUP = "tcd-7tg"
LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class SlotSettings:
    mode: str = "flock"
    warning_seconds: float = 60
    cooldown_seconds: float = 1

    def __post_init__(self):
        if self.mode not in {"required", "flock", "local"}:
            raise ValueError("Invalid TG7_RESOURCE_MODE; expected required or local")
        if not 0 < self.warning_seconds <= 3600 or not 0 <= self.cooldown_seconds <= 60:
            raise ValueError("Invalid shared resource timing")

    def admission(self):
        if self.mode == "local":
            return None
        if sys.platform != "linux":
            raise ValueError("TG7_RESOURCE_MODE=flock requires Linux; select local explicitly for development")
        return FlockSlot(self)


class SlotFileError(OSError):
    """The lock path does not match the provisioned file."""


def _identity(metadata):
    return metadata.st_dev, metadata.st_ino


def _check(metadata, *, kind, mode, uid, gid):
    if (stat.S_IFMT(metadata.st_mode), stat.S_IMODE(metadata.st_mode),
            metadata.st_uid, metadata.st_gid) != (kind, mode, uid, gid):
        raise SlotFileError("unexpected_metadata")


class FlockSlot:
    def __init__(self, settings: SlotSettings, *, path=LOCK_PATH, uid=0, gid=None):
        # Service settings fix path and ownership. Overrides allow unprivileged Linux tests.
        self.settings = settings
        self._path = path
        self._uid = uid
        self._gid = gid
        self._held = False
        self._next_acquire = 0.0

    def check_configuration(self) -> None:
        with self._open():
            pass

    def _verify(self, directory, fd, gid):
        folder = os.fstat(directory)
        named_folder = self._path.parent.lstat()
        for metadata in (folder, named_folder):
            _check(metadata, kind=stat.S_IFDIR, mode=0o750, uid=self._uid, gid=gid)
        opened = os.fstat(fd)
        named = os.stat(self._path.name, dir_fd=directory, follow_symlinks=False)
        for metadata in (opened, named):
            _check(metadata, kind=stat.S_IFREG, mode=0o660, uid=self._uid, gid=gid)
        if _identity(folder) != _identity(named_folder) or _identity(opened) != _identity(named):
            raise SlotFileError("path_replaced")

    @contextmanager
    def _open(self):
        import grp

        gid = self._gid
        if gid is None:
            try:
                gid = grp.getgrnam(LOCK_GROUP).gr_gid
            except KeyError as exc:
                raise SlotFileError("missing_group") from exc
        flags = os.O_CLOEXEC | os.O_NOFOLLOW
        directory = os.open(self._path.parent, os.O_RDONLY | os.O_DIRECTORY | flags)
        try:
            _check(os.fstat(directory), kind=stat.S_IFDIR, mode=0o750, uid=self._uid, gid=gid)
            before = os.stat(self._path.name, dir_fd=directory, follow_symlinks=False)
            _check(before, kind=stat.S_IFREG, mode=0o660, uid=self._uid, gid=gid)
            fd = os.open(self._path.name, os.O_RDWR | os.O_NONBLOCK | flags, dir_fd=directory)
            try:
                self._verify(directory, fd, gid)
                if _identity(before) != _identity(os.fstat(fd)):
                    raise SlotFileError("path_replaced")
                yield directory, fd, gid
            finally:
                os.close(fd)
        finally:
            os.close(directory)

    @asynccontextmanager
    async def __call__(self, stopped: asyncio.Event):
        if media_slot_fd.get() is not None:
            raise ConversionError("resource_unavailable", "Nested resource admission is not supported.")
        started = monotonic()
        warned = False
        claimed = None
        state = "cancelled"
        conversion_code = conversion_stage = "-"
        try:
            with ExitStack() as lease:
                while not stopped.is_set():
                    if not self._held and monotonic() >= self._next_acquire:
                        try:
                            fd = self._try_acquire(lease)
                        except OSError as exc:
                            state = "unavailable"
                            reason = (str(exc) if isinstance(exc, SlotFileError)
                                      else errno.errorcode.get(exc.errno, "IO"))
                            LOG.warning("resource_slot refused reason=%s wait_seconds=%.3f", reason,
                                        monotonic() - started)
                            raise ConversionError("resource_unavailable", "Conversion resource unavailable.") from exc
                        if fd is not None:
                            break
                    waited = monotonic() - started
                    if not warned and waited >= self.settings.warning_seconds:
                        warned = True
                        LOG.warning("resource_slot long_wait wait_seconds=%.3f", waited)
                    try:
                        await asyncio.wait_for(stopped.wait(), timeout=uniform(0.2, 0.5))
                    except TimeoutError:
                        pass
                else:
                    raise ConversionError("cancelled", "Resource wait cancelled.")
                self._held = True
                claimed = monotonic()
                LOG.info("resource_slot acquired wait_seconds=%.3f", claimed - started)
                state = "completed"
                token = media_slot_fd.set(fd)
                try:
                    yield
                except asyncio.CancelledError:
                    state = "cancelled"
                    raise
                except ConversionError as exc:
                    state = "conversion_error"
                    if re.fullmatch(r"[a-z_][a-z_0-9]{0,39}", exc.code):
                        conversion_code = exc.code
                    if exc.stage and re.fullmatch(r"[a-z_][a-z_0-9]{0,39}", exc.stage):
                        conversion_stage = exc.stage
                    raise
                except BaseException:
                    state = "operation_error"
                    raise
                finally:
                    media_slot_fd.reset(token)
        finally:
            if claimed is not None:
                ended = monotonic()
                self._next_acquire = ended + self.settings.cooldown_seconds
                self._held = False
                LOG.info("resource_slot released reason=%s hold_seconds=%.3f code=%s stage=%s",
                         "cancelled" if stopped.is_set() else state, ended - claimed,
                         conversion_code, conversion_stage)
            elif state == "cancelled":
                LOG.info("resource_slot cancelled wait_seconds=%.3f", monotonic() - started)

    def _try_acquire(self, lease):
        import fcntl

        with ExitStack() as candidate:
            directory, fd, gid = candidate.enter_context(self._open())
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                if exc.errno != errno.EWOULDBLOCK:
                    raise
                return None
            self._verify(directory, fd, gid)
            lease.enter_context(candidate.pop_all())
            return fd

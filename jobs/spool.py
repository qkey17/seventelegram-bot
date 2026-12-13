"""Exclusive local spool ownership and conservative recovery."""

import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
from uuid import uuid4

MARKER = ".7tg-run.json"


def _plain(path: Path, kind) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return kind(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400


def boot_id() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        value = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    except OSError:
        return None
    return value if re.fullmatch(r"[a-f0-9-]{36}", value) else None


class Spool:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.lock = None
        self.boot = boot_id()

    def acquire(self):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock_path = self.root / ".7tg.lock"
        if (lock_path.exists() or lock_path.is_symlink()) and not _plain(lock_path, stat.S_ISREG):
            raise OSError("Invalid spool lock path")
        handle = lock_path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            handle.close()
            raise
        self.lock = handle

    def release(self):
        if self.lock is not None:
            self.lock.close()
            self.lock = None

    def _mark(self, directory: Path, complete: bool):
        # An incomplete marker is harmless: recovery requires a valid record.
        temporary = directory / ".7tg-marker.part"
        with temporary.open("x", encoding="ascii") as stream:
            json.dump({"owner": "7TG-spool-v1", "run": directory.name,
                       "boot": self.boot, "complete": complete}, stream)
        temporary.replace(directory / MARKER)

    def create(self):
        path = self.root / f"run-{uuid4().hex}"
        path.mkdir(mode=0o700)
        self._mark(path, False)
        return path

    def finish(self, directory: Path):
        self._mark(directory, True)
        self.recover()

    def _record(self, directory: Path):
        if not re.fullmatch(r"run-[0-9a-f]{32}", directory.name) or not _plain(directory, stat.S_ISDIR):
            return None
        marker = directory / MARKER
        if not _plain(marker, stat.S_ISREG) or marker.stat().st_size > 512:
            return None
        record = json.loads(marker.read_bytes())
        if isinstance(record, dict) and record.get("owner") == "7TG-spool-v1" and record.get("run") == directory.name:
            return record
        return None

    def recover_confirmed_stopped(self, name: str):
        """Offline operator confirmed the old service and all descendants exited."""
        if self.lock is None:
            raise RuntimeError("Spool lock required")
        if not re.fullmatch(r"run-[0-9a-f]{32}", name):
            raise ValueError("Invalid run name")
        directory = self.root / name
        if self._record(directory) is None:
            raise ValueError("Unverified run ownership")
        shutil.rmtree(directory)

    def recover(self):
        if self.lock is None:
            raise RuntimeError("Spool lock required")
        for directory in self.root.iterdir():
            try:
                record = self._record(directory)
                if record is None:
                    continue
                old_boot = record.get("boot")
                rebooted = bool(self.boot and isinstance(old_boot, str)
                                and re.fullmatch(r"[a-f0-9-]{36}", old_boot) and old_boot != self.boot)
                if record.get("complete") is True or rebooted:
                    shutil.rmtree(directory)
            except (OSError, ValueError, UnicodeError):
                # Retain unverifiable leftovers for accounting.
                continue

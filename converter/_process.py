"""Deadline and cancellation shared by the media subprocesses."""

from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
import os
from pathlib import Path
import signal
import subprocess
from time import monotonic
from typing import Protocol


# Scheduler admission sets this only around a protected conversion. It stays
# close-on-exec everywhere except the media commands launched by Deadline.run.
media_slot_fd: ContextVar[int | None] = ContextVar("media_slot_fd", default=None)


class Cancellation(Protocol):
    def is_set(self) -> bool: ...


class ConversionError(Exception):
    """A stable error code and a short, path-free diagnostic."""

    def __init__(self, code: str, message: str, details: dict | None = None, *, stage: str | None = None):
        super().__init__(message)
        self.code = code
        self.details = details
        self.stage = stage


@contextmanager
def conversion_stage(stage: str):
    try:
        yield
    except ConversionError as exc:
        if exc.stage is None:
            exc.stage = stage
        raise
    except OSError as exc:
        raise ConversionError("io_error", "Unable to access conversion files.", stage=stage) from exc


class Deadline:
    def __init__(self, seconds: float, cancel: Cancellation | None):
        self.end = monotonic() + seconds
        self.cancel = cancel

    def check(self) -> float:
        if self.cancel is not None and self.cancel.is_set():
            raise ConversionError("cancelled", "Conversion cancelled.")
        remaining = self.end - monotonic()
        if remaining <= 0:
            raise ConversionError("timeout", "Conversion exceeded its time limit.")
        return remaining

    def before_cleanup(self, reserve: float) -> "Deadline":
        limit = Deadline(0, self.cancel)
        limit.end = self.end - reserve
        return limit

    def run(self, command: list[str], *, cwd: Path | None = None, stdin: Path | None = None,
            stdout: Path | None = None, receive: bool = False) -> subprocess.CompletedProcess:
        self.check()
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG")
               if key in os.environ}
        env.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1",
                   PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")
        with ExitStack() as file_handles:
            input_stream = file_handles.enter_context(stdin.open("rb")) if stdin is not None else subprocess.DEVNULL
            output = file_handles.enter_context(stdout.open("wb")) if stdout is not None else subprocess.DEVNULL
            fd = media_slot_fd.get()
            inheritance = {"pass_fds": (fd,)} if fd is not None else {}
            self.check()
            try:
                proc = subprocess.Popen(
                    command, stdin=input_stream, stdout=subprocess.PIPE if receive else output,
                    stderr=subprocess.DEVNULL, env=env, cwd=cwd, start_new_session=os.name == "posix",
                    creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                    **inheritance,
                )
            except FileNotFoundError as exc:
                raise ConversionError("dependency_missing", "A required media executable was not found.") from exc
            finished = False
            try:
                while True:
                    try:
                        seconds = min(0.05, self.check())
                        received, _ = proc.communicate(timeout=seconds)
                    except subprocess.TimeoutExpired:
                        continue
                    self.check()
                    finished = True
                    return subprocess.CompletedProcess(command, proc.returncode, received)
            finally:
                if not finished:
                    try:
                        # Even an exited leader can have a live group member.
                        if os.name == "posix":
                            os.killpg(proc.pid, signal.SIGKILL)
                        elif proc.poll() is None:
                            proc.kill()
                    except ProcessLookupError:
                        pass
                    # Reap the leader and join the pipe readers before giving up
                    # the caller's descriptor or its working directory.
                    proc.communicate()
                if proc.stdout is not None:
                    proc.stdout.close()

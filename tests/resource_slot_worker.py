"""Independent Linux holder and contender used by test_resource_slot."""

import asyncio
import fcntl
import os
from pathlib import Path
import subprocess
import sys

async def hold(path, mode, folder, executable):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from converter._process import Deadline
    from converter.core import Options, _render
    from jobs.resource_slot import FlockSlot, SlotSettings
    from jobs.scheduler import blocking

    slot = FlockSlot(SlotSettings(), path=path, uid=os.getuid(), gid=os.getgid())
    async with slot(asyncio.Event()):
        deadline = Deadline(25, None)
        if mode == "decoder":
            await blocking(_render, folder / "source.png", folder, Options(), deadline)
        else:
            raw_input = ["-f", "rawvideo", "-pixel_format", "rgb24",
                         "-video_size", "2x2", "-framerate", "1", "-i", str(folder / "raw")]
            command = [executable, "-v", "error", *raw_input]
            if mode == "ffmpeg":
                command += ["-f", "null", "-"]
            elif mode == "nested":
                # A cooperating intermediate worker forwards the descriptor to
                # an exec in its own group, just as any future media wrapper must.
                code = """
from pathlib import Path
import os, subprocess, sys
lock = os.stat(sys.argv[1])
matches = [int(fd.name) for fd in Path('/proc/self/fd').iterdir()
           if fd.exists() and (fd.stat().st_dev, fd.stat().st_ino) == (lock.st_dev, lock.st_ino)]
assert len(matches) == 1
sys.exit(subprocess.call(sys.argv[2:], pass_fds=tuple(matches)))
"""
                command = [sys.executable, "-c", code, str(path), *command]
            await blocking(deadline.run, command)


if __name__ == "__main__":
    action, name, *args = sys.argv[1:]
    lock_path = Path(name)
    if action == "probe":
        fd = os.open(lock_path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            sys.exit(1)
        finally:
            os.close(fd)
    elif action == "hold":
        mode, folder, executable = args
        asyncio.run(hold(lock_path, mode, Path(folder), executable))

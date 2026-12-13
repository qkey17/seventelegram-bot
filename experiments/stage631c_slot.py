"""Exercise real media binaries under a private crash test flock on Linux."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from converter._process import media_slot_fd
from jobs.resource_slot import SlotSettings
from jobs.scheduler import blocking
from stage631a_oracle import host_available, resource_group, MIB


async def main():
    resource_group(ROOT)
    binary = ROOT / ".media" / "bin"
    if not all((binary / name).is_file() for name in ("ffmpeg", "ffprobe")):
        raise RuntimeError("Release media toolchain missing")
    env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"]}
    gate = SlotSettings("required").admission()
    tests = ("sigkill_owner_real_ffmpeg", "sigkill_owner_real_ffprobe",
             "sigkill_owner_and_intermediate_real_nested_ffprobe", "timeout_start_error_and_close_on_exec_do_not_leak")
    for name in tests:
        if host_available() < 350 * MIB:
            raise RuntimeError("Insufficient host headroom")
        stopped = asyncio.Event()
        timer = asyncio.get_running_loop().call_later(7, stopped.set)
        try:
            async with gate(stopped):
                result = await blocking(subprocess.run, [
                    sys.executable, "-m", "unittest", "discover", "-s", "tests",
                    "-p", "test_resource_slot.py", "-k", name, "-v",
                ], env=env, cwd=ROOT, capture_output=True, text=True, timeout=28,
                    pass_fds=(media_slot_fd.get(),))
            if result.returncode or "Ran 1 test" not in result.stderr or "skipped" in result.stderr:
                print(result.stderr, file=sys.stderr)
                raise RuntimeError(f"FAILED {name}")
            print(f"PASS {name}", flush=True)
        finally:
            timer.cancel()


if __name__ == "__main__":
    asyncio.run(main())

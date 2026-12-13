"""Bounded Oracle qualification. Uses public local fixtures and never starts Telegram."""

import argparse
import asyncio
from contextlib import asynccontextmanager, suppress
import hashlib
import json
import os
from pathlib import Path
import resource
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic
import unittest

import psutil

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import Settings
from converter._process import media_slot_fd
from converter.core import convert
from jobs.resource_slot import LOCK_PATH, SlotSettings
from jobs.scheduler import Scheduler, blocking
from seven_tv.api import Emote, Target, Variant

MIB = 1024**2
START_MEM = 350 * MIB
STOP_MEM = 225 * MIB
MIN_DISK = 2 * 1024**3
SCRATCH_CAP = 40 * MIB
SOURCES = ROOT / "experiments" / "artifacts" / "sources"
# Two contrasting static files and four animated files, including the Stage 2 stress fixture.
SAMPLES = (
    ("paidchatter-4x.webp", "01HFBXR8GG0003CV8WEE0DKACP", False),
    ("maelle-4x.png", "01JWGARJEEVEWNW5HVX45N8D6X", False),
    ("shto-4x.webp", "01G6REDHHR00068806HB3KD81P", True),
    ("catclap-4x.webp", "01H9D5QNVR0005XNK7Z4N9D90F", True),
    ("beercat-4x.webp", "01J21D8BKG0009X8NKB0YNM4BS", True),
    ("dance-4x.webp", "01F6PWXW5R0005589X3BDJC4QC", True),
    ("dance-4x.webp", "01F6PWXW5R0005589X3BDJC4QC", True),
)


def cgroup() -> Path:
    path = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1])
    cpu, period = (path / "cpu.max").read_text().split()
    if (cpu == "max" or int(cpu) > int(period)
            or (path / "memory.max").read_text().strip() != str(256 * MIB)
            or (path / "memory.swap.max").read_text().strip() != "0"
            or int((path / "pids.max").read_text()) > 48):
        raise RuntimeError("Unsafe qualification cgroup")
    return path


def available_ram() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("MemAvailable unavailable")


def require_headroom(work: Path) -> None:
    if available_ram() < START_MEM or shutil.disk_usage(work).free < MIN_DISK:
        raise RuntimeError("Qualification stopped before work: host resource headroom")


@asynccontextmanager
async def guarded_slot(gate):
    stop = asyncio.Event()
    timer = asyncio.get_running_loop().call_later(8, stop.set)
    try:
        async with gate(stop):
            timer.cancel()
            yield
    finally:
        timer.cancel()


PROBE = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(1)
finally:
    os.close(fd)
"""


async def shared(work):
    require_headroom(work)
    gate = SlotSettings().admission()
    command = [sys.executable, "-c", PROBE, str(LOCK_PATH)]
    async with guarded_slot(gate):
        info = os.fstat(media_slot_fd.get())
        denied = await blocking(subprocess.run, command, timeout=2)
        if denied.returncode != 1:
            raise RuntimeError("Independent process was not excluded")
    admitted = await blocking(subprocess.run, command, timeout=2)
    if admitted.returncode != 0:
        raise RuntimeError("Post-release probe contended or failed")
    print(json.dumps({"test": "shared", "dev": info.st_dev, "ino": info.st_ino,
                      "busy_during": True, "available_after": True}), flush=True)


def tests_in(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from tests_in(test)
        else:
            yield test.id()


async def private(work, pattern, selection):
    gate = SlotSettings().admission()
    tests = list(tests_in(unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern=pattern)))
    if selection:
        tests = [name for name in tests if any(part in name for part in selection)]
    if not tests:
        raise RuntimeError("No matching tests")
    for name in sorted(tests):
        require_headroom(work)
        command = [sys.executable, "-m", "unittest", "discover", "-s", "tests",
                   "-p", pattern, "-k", name, "-v"]
        async with guarded_slot(gate):
            # A distinct inode is used by all private tests. Keep the host
            # lease in their runner while it starts and joins its descendants.
            result = await blocking(subprocess.run, command, cwd=ROOT, timeout=27,
                                    capture_output=True, text=True, pass_fds=(media_slot_fd.get(),))
        output = result.stderr
        if result.returncode or "Ran 1 test" not in output or "skipped" in output:
            print(output, file=sys.stderr, flush=True)
            raise RuntimeError(f"Qualification test failed or skipped: {name}")
        print(f"PASS {name}", flush=True)


class Monitor:
    def __init__(self, spool, loop, stop_job, baseline_bytes):
        self.spool = spool
        self.loop = loop
        self.stop_job = stop_job
        self.process = psutil.Process()
        self.baseline_bytes = baseline_bytes
        self.samples = []
        self.stop_reason = None
        self.finished = Event()
        self.thread = Thread(target=self.watch, name="oracle-sampler")

    def take(self):
        rss = self.process.memory_info().rss
        child_rss = 0
        children = self.process.children(recursive=True)
        for child in children:
            with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                child_rss += child.memory_info().rss
        size = 0
        for directory, _, names in os.walk(self.spool):
            for name in names:
                with suppress(FileNotFoundError):
                    size += (Path(directory) / name).stat().st_size
        return child_rss + rss, rss, len(children), max(0, size - self.baseline_bytes), available_ram()

    def watch(self):
        while not self.finished.is_set():
            try:
                sample = self.take()
                self.samples.append(sample)
                if sample[4] < STOP_MEM:
                    self.stop_reason = "host_ram_floor"
                elif sample[3] > SCRATCH_CAP:
                    self.stop_reason = "scratch_floor_exceeded"
                elif shutil.disk_usage(self.spool).free < MIN_DISK:
                    self.stop_reason = "host_disk_floor"
            except (OSError, RuntimeError, psutil.Error):
                self.stop_reason = "sampler_unavailable"
            if self.stop_reason:
                self.loop.call_soon_threadsafe(self.stop_job)
                return
            self.finished.wait(0.025)

    def measure(self, offset=0):
        samples = self.samples[offset:]
        if not samples:
            raise RuntimeError("No observations for media sample")
        return dict(tree_peak_rss=max(row[0] for row in samples),
                    app_peak_rss=max(row[1] for row in samples),
                    peak_children=max(row[2] for row in samples),
                    peak_temp_bytes=max(row[3] for row in samples),
                    host_min_available=min(row[4] for row in samples),
                    observations=len(samples))


def cpu_time(who):
    usage = resource.getrusage(who)
    return usage.ru_utime + usage.ru_stime


async def benchmark(work, cg):
    # Include the modules used by the real entry point. No Bot, network or token.
    __import__("main")
    timing = {}
    previous_release = None
    reports = []
    job = None
    current = None
    gate = SlotSettings().admission()

    @asynccontextmanager
    async def admission(stopped):
        nonlocal previous_release
        waiting = monotonic()
        async with gate(stopped):
            began = monotonic()
            timing["slot_wait_seconds"] = began - waiting
            timing["after_previous_release_seconds"] = began - previous_release if previous_release else None
            yield
        ended = monotonic()
        timing["slot_hold_seconds"] = ended - began
        previous_release = ended

    def measured_convert(source, directory, options, *, cancel):
        myself, children = cpu_time(resource.RUSAGE_SELF), cpu_time(resource.RUSAGE_CHILDREN)
        before = monotonic()
        result = convert(source, directory, options, cancel=cancel)
        timing.update(core_seconds=monotonic() - before,
                      app_cpu_seconds=cpu_time(resource.RUSAGE_SELF) - myself,
                      child_cpu_seconds=cpu_time(resource.RUSAGE_CHILDREN) - children,
                      duration_ms=result.duration_ms, fps=result.fps, truncated=result.truncated,
                      frames=result.frames, has_alpha=result.has_alpha, resolution=[result.width, result.height],
                      validation=result.validation, attempts=len(result.attempts))
        return result

    class LocalClient:
        async def fetch(self, target):
            filename, _, animated = current
            source = SOURCES / filename
            extension = source.suffix[1:]
            return (Emote(target.id, filename, animated,
                          (Variant(f"4x.{extension}", extension, 100, 100, 2 if animated else 1,
                                   source.stat().st_size),)),)

        async def download(self, emote, variant, target):
            await blocking(shutil.copyfile, SOURCES / current[0], target)

        async def close(self):
            pass

    def stop_current_job():
        if job is not None:
            scheduler.cancel(job.id, job.owner, job.chat)

    async def deliver(result, directory):
        [item] = result.items
        if item.state == "success":
            with (directory / item.filename).open("rb") as stream:
                timing["output_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
            return "checked"
        return "failed"

    with TemporaryDirectory(dir=work, prefix="benchmark-") as temporary:
        spool = Path(temporary)
        require_headroom(spool)
        scheduler = Scheduler(LocalClient(), spool, Settings.from_env().jobs,
                              admission=admission, convert_file=measured_convert)
        scheduler.start()
        if scheduler.limits.workers != 1 or scheduler.limits.job_seconds != 3600:
            await scheduler.close()
            raise RuntimeError("Benchmark requires the standard job limits")
        # The live spool marker and its own lock are expected between jobs.
        baseline_bytes = sum(path.stat().st_size for path in spool.rglob("*") if path.is_file())
        monitor = Monitor(spool, asyncio.get_running_loop(), stop_current_job, baseline_bytes)
        monitor.thread.start()
        try:
            for current in SAMPLES:
                require_headroom(spool)
                if monitor.stop_reason:
                    raise RuntimeError(monitor.stop_reason)
                timing.clear()
                before = monitor.take()
                offset = len(monitor.samples)
                start = monotonic()
                job = scheduler.submit(1, 1, Target("emote", current[1]), deliver=deliver)
                async with asyncio.timeout(30):
                    result = await job.wait()
                if monitor.stop_reason:
                    raise RuntimeError(monitor.stop_reason)
                [item] = result.items
                if (result.delivery != "checked" or item.state != "success" or job.directory.exists()
                        or timing.get("validation") != "local"):
                    raise RuntimeError(f"Unqualified output: {current[0]} {item.code or result.code}")
                after = monitor.take()
                if after[2] or after[3] or scheduler.reserved_bytes != 32 * MIB:
                    raise RuntimeError("Residual child, staged output or reservation")
                measurement = dict(source=current[0], source_id=current[1], source_bytes=(SOURCES / current[0]).stat().st_size,
                                   format=item.format, bytes=item.bytes, job_seconds=monotonic() - start,
                                   idle_app_rss_before=before[1], idle_app_rss_after=after[1],
                                   residual_children=after[2], residual_temp_bytes=after[3],
                                   **timing, **monitor.measure(offset))
                reports.append(measurement)
                print(json.dumps(measurement), flush=True)
        finally:
            await scheduler.close()
            monitor.finished.set()
            monitor.thread.join()
        print(json.dumps(dict(summary=monitor.measure(), cgroup_memory_peak=int((cg / "memory.peak").read_text()),
                              cgroup_memory_events=(cg / "memory.events").read_text().splitlines(),
                              cgroup_cpu=(cg / "cpu.stat").read_text().splitlines(),
                              spool_baseline_bytes=baseline_bytes, post_available=available_ram(),
                              samples=len(reports))), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=("shared", "private", "core", "benchmark"))
    parser.add_argument("work", type=Path)
    parser.add_argument("selection", nargs="*")
    args = parser.parse_args()
    cg = cgroup()
    require_headroom(args.work)
    if args.phase == "shared":
        asyncio.run(shared(args.work))
    elif args.phase in {"private", "core"}:
        pattern = "test_resource_slot.py" if args.phase == "private" else "test_core.py"
        asyncio.run(private(args.work, pattern, args.selection))
    else:
        asyncio.run(benchmark(args.work, cg))


if __name__ == "__main__":
    main()

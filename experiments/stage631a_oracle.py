"""Probe one real 7TV emote through the scheduler in an isolated Linux scope."""

import argparse
import asyncio
from contextlib import suppress
from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sys
from threading import Event, Thread
from time import monotonic

MIB = 1024**2
SHTO = "01G6REDHHR00068806HB3KD81P"
DANCE = "01F6PWXW5R0005589X3BDJC4QC"
BEERCAT = "01J21D8BKG0009X8NKB0YNM4BS"
CATCLAP = "01H9D5QNVR0005XNK7Z4N9D90F"
PARTYPLS = "01H4HX3GX8000AD0ZSNEJNWSP8"


def read_numbers(path):
    return {key: int(value) for key, value in (line.split() for line in path.read_text().splitlines())}


def host_available():
    return next(int(line.split()[1]) * 1024 for line in Path("/proc/meminfo").read_text().splitlines()
                if line.startswith("MemAvailable:"))


def resource_group(work):
    group = Path("/sys/fs/cgroup" + Path("/proc/self/cgroup").read_text().strip().split("::", 1)[1])
    cpu, period = map(int, (group / "cpu.max").read_text().split())
    if (cpu > period or (group / "memory.high").read_text().strip() != str(192 * MIB)
            or (group / "memory.max").read_text().strip() != str(256 * MIB)
            or (group / "memory.swap.max").read_text().strip() != "0"
            or int((group / "pids.max").read_text()) > 48):
        raise RuntimeError("Unsafe cgroup")
    if host_available() < 350 * MIB or shutil.disk_usage(work).free < 2048 * MIB:
        raise RuntimeError("Insufficient host headroom")
    return group


def sample(group, work):
    rss = 0
    for pid in (group / "cgroup.procs").read_text().split():
        with suppress(FileNotFoundError, ProcessLookupError):
            for line in Path("/proc", pid, "status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    rss += int(line.split()[1]) * 1024
    disk = 0
    for directory, _, names in os.walk(work):
        for name in names:
            with suppress(FileNotFoundError):
                disk += (Path(directory) / name).stat().st_size
    return rss, disk, host_available()


async def check(args, group):
    sys.path.insert(0, str(args.code.resolve()))
    from converter.core import Options, convert
    from jobs.resource_slot import SlotSettings
    from jobs.scheduler import Limits, Scheduler
    from seven_tv.api import SevenTV, Target

    readings = {}

    class Client(SevenTV):
        async def fetch(self, target):
            begun = monotonic()
            result = await super().fetch(target)
            readings["metadata_seconds"] = round(monotonic() - begun, 3)
            readings["variants"] = [v.name for v in result[0].variants[:2]]
            return result

        async def download(self, emote, variant, path):
            begun = monotonic()
            await super().download(emote, variant, path)
            readings.update(source=variant.name, source_bytes=path.stat().st_size,
                            source_sha256=sha256(path.read_bytes()).hexdigest(),
                            download_seconds=round(monotonic() - begun, 3))

    def measured(source, work, options, *, cancel):
        result = convert(source, work, options, cancel=cancel)
        readings.update(core_ms=result.elapsed_ms, bytes=result.bytes, fps=result.fps,
                        duration_ms=result.duration_ms, frames=result.frames, alpha=result.has_alpha,
                        crf=result.crf, stop=result.stop_reason, validation=result.validation,
                        profile=getattr(result, "profile", None),
                        trials=[dict(crf=a.crf, status=a.status, bytes=a.bytes,
                                     stage=getattr(a, "stage", None), code=getattr(a, "code", None),
                                     sampling=getattr(a, "sampling", None))
                                for a in result.attempts])
        return result

    gate = SlotSettings("required").admission()
    options = Options(timeout_seconds=args.timeout)
    if args.bundled:
        from config import conversion_settings

        options = replace(conversion_settings(args.code), timeout_seconds=args.timeout)
        if options.color_sampling != "adaptive":
            raise RuntimeError("Bundled tools were not selected")
    scheduler = Scheduler(Client(), args.work, Limits(idle_seconds=55), admission=gate,
                          options=options, convert_file=measured)
    scheduler.start()
    loop = asyncio.get_running_loop()
    finished = Event()
    measurements = []
    guard = []
    initial_cpu = read_numbers(group / "cpu.stat")["usage_usec"]
    initial_memory = read_numbers(group / "memory.events")

    def watch():
        while not finished.is_set():
            row = sample(group, args.work)
            measurements.append(row)
            if row[2] < 225 * MIB or row[1] > 32 * MIB:
                guard.append("host_ram" if row[2] < 225 * MIB else "scratch")
                loop.call_soon_threadsafe(scheduler.cancel, job.id, 1, 1)
                return
            finished.wait(0.025)

    try:
        job = scheduler.submit(1, 1, Target("emote", args.emote))
        sampler = Thread(target=watch)
        sampler.start()
        try:
            result = await job.wait()
            readings.update(outcomes=[dict(state=item.state, code=item.code) for item in result.items],
                            job_code=result.code)
        finally:
            finished.set()
            sampler.join()
    finally:
        await scheduler.close()
    events = read_numbers(group / "memory.events")
    readings.update(
        cpu_seconds=(read_numbers(group / "cpu.stat")["usage_usec"] - initial_cpu) / 1_000_000,
        cgroup_memory_peak=int((group / "memory.peak").read_text()),
        cgroup_events={key: events[key] - value for key, value in initial_memory.items()},
        peak_tree_rss=max(row[0] for row in measurements), scratch_peak=max(row[1] for row in measurements),
        host_ram_min=min(row[2] for row in measurements), guard=guard,
        remaining_work_files=sum(path.is_file() for path in args.work.rglob("*")),
        remaining_children=len((group / "cgroup.procs").read_text().split()) - 1,
    )
    print(json.dumps(readings, ensure_ascii=True), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("code", type=Path)
    parser.add_argument("work", type=Path)
    parser.add_argument("--emote", choices=(SHTO, DANCE, BEERCAT, CATCLAP, PARTYPLS), default=SHTO)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--bundled", action="store_true")
    args = parser.parse_args()
    asyncio.run(check(args, resource_group(args.work)))

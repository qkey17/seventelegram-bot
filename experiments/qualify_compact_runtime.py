"""Qualify unchanged compact binaries against Oracle's updated libc, via required v2."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
import shutil
from threading import Event, Thread
from time import monotonic

from config import conversion_settings
from converter.core import convert
from editor.validation import validate
from jobs.resource_slot import SlotSettings
from jobs.scheduler import Limits, Scheduler, blocking
from seven_tv.api import Emote, Page, Target, Variant
from stage631a_oracle import resource_group, sample, read_numbers

ROOT = Path(__file__).resolve().parent
FIXTURES = {
    'dance-4x.webp': 'b29ae42dce85ff9b3a40e963b50265ec2ab85bfd2ac0325c21afb4a50e1dc44c',
    '97-4x.webp': 'f9593f86db3ff4624ddfc65be33ea0e76b816bd767271ebdfb332cbcb97a0925',
    '283-4x.webp': '41162aae1fb5a29a525ed0f56a7bf27d4d314d5d3fa0b1aa290a9115e7a3a1db',
}

class LocalClient:
    current = None

    async def pages(self, target):
        path = ROOT / 'fixtures' / self.current
        variant = Variant('4x.webp', 'webp', 100, 100, 2, path.stat().st_size)
        yield Page(1, (Emote(target.id, path.name, True, (variant,)),))

    async def download(self, emote, variant, destination):
        await blocking(shutil.copyfile, ROOT / 'fixtures' / self.current, destination)

    async def close(self):
        pass

async def main():
    work = ROOT / 'spool'
    work.mkdir(mode=0o700)
    group = resource_group(work)
    initial = read_numbers(group / 'memory.events')
    options = conversion_settings(ROOT)
    assert options.color_sampling == '420' and options.timeout_seconds == 20
    gate = SlotSettings('required', protocol='v2').admission()
    gate.check_configuration()
    client = LocalClient()
    measurements = []
    stopped = Event()
    guard = []
    job = None
    loop = asyncio.get_running_loop()
    report = {}

    def measured(source, directory, options, *, cancel):
        result = convert(source, directory, options, cancel=cancel)
        assert result.validation == 'local' and result.has_alpha and result.bytes <= 65_000
        ready = validate(result.path.read_bytes(), options.ffmpeg, options.ffprobe, cancel=cancel)
        assert ready['ready'] and ready['alpha'] and ready['format'] == 'webm'
        report.update(bytes=result.bytes, core_ms=result.elapsed_ms, duration_ms=result.duration_ms,
                      fps=result.fps, frames=result.frames, attempts=len(result.attempts),
                      sha256=sha256(result.path.read_bytes()).hexdigest(), editor_validation=ready)
        return result

    scheduler = Scheduler(client, work, Limits(workers=1, idle_seconds=60), options=options,
                          admission=gate, convert_file=measured)

    def watch():
        while not stopped.is_set():
            reading = sample(group, work)
            measurements.append(reading)
            if reading[2] < 225 * 1024**2 or reading[1] > 40 * 1024**2:
                guard.append('resource_floor')
                if job is not None:
                    loop.call_soon_threadsafe(scheduler.cancel, job.id, 1, 1)
                return
            stopped.wait(.025)

    async def deliver(*args):
        pass

    scheduler.start()
    monitor = Thread(target=watch)
    monitor.start()
    try:
        for name, digest in FIXTURES.items():
            assert sha256((ROOT/'fixtures'/name).read_bytes()).hexdigest() == digest
            assert not guard
            client.current = name
            report.clear()
            start = monotonic()
            job = scheduler.submit(1, 1, Target('emote', '01F6PWXW5R0005589X3BDJC4QC'), send=deliver)
            result = await job.wait()
            assert result.delivery == 'sent' and len(result.items) == 1 and result.items[0].state == 'success'
            print(json.dumps(dict(source=name, input_sha256=digest, wall_seconds=monotonic()-start, **report)), flush=True)
            assert not job.directory.exists()
    finally:
        stopped.set()
        monitor.join()
        await scheduler.close()
    events = read_numbers(group/'memory.events')
    stats = dict(peak_tree_rss=max(row[0] for row in measurements), min_mem_available=min(row[2] for row in measurements),
                 scratch_peak=max(row[1] for row in measurements), cgroup_memory_peak=int((group/'memory.peak').read_text()),
                 events={key:events[key]-initial[key] for key in events}, guard=guard,
                 remaining_files=[p.name for p in work.rglob('*') if p.is_file()],
                 remaining_children=len((group/'cgroup.procs').read_text().split())-1)
    print(json.dumps(stats), flush=True)
    assert not guard and all(stats['events'][x]==0 for x in ('high','max','oom','oom_kill')) and stats['remaining_children']==0
    assert set(stats['remaining_files']) <= {'.7tg.lock'}

if __name__ == '__main__':
    asyncio.run(main())

"""Measure bounded set processing using synthetic GraphQL, CDN and media."""

import argparse
import asyncio
import json
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from types import SimpleNamespace
from zipfile import ZipFile

import httpx
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jobs.scheduler import Scheduler
from seven_tv.api import PAGE_SIZE, SevenTV, Target

SET = Target("set", "01GBR7BNWR0003SYPQPW4C8XPC")
EMOTE = "01G6REDHHR00068806HB3KD81P"
BODY = b"RIFF0000WEBP" + bytes(4096 - 12)


class Body(httpx.AsyncByteStream):
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data


class Source:
    def __init__(self, count):
        self.count = count
        self.pages = 0

    def __call__(self, request):
        if request.method == "GET":
            if request.url.host != "cdn.7tv.app":
                raise AssertionError("Unexpected GET")
            return httpx.Response(200, stream=Body(BODY))
        variables = json.loads(request.content)["variables"]
        self.pages += 1
        assert variables["page"] == self.pages and variables["size"] == PAGE_SIZE
        start = (self.pages - 1) * PAGE_SIZE
        media = {"id": EMOTE, "deleted": False, "flags": {"animated": False, "private": False},
                 "images": [{"url": f"https://cdn.7tv.app/emote/{EMOTE}/4x.webp", "mime": "image/webp",
                             "size": len(BODY), "width": 128, "height": 100, "frameCount": 1}]}
        rows = [{"alias": f"sample-{i}", "emote": media} for i in range(start, min(start + PAGE_SIZE, self.count))]
        result = {"data": {"emoteSets": {"emoteSet": {"id": SET.id, "updatedAt": "fixture",
                   "emotes": {"items": rows, "totalCount": self.count}}}}}
        return httpx.Response(200, stream=Body(json.dumps(result).encode()))


def fake_convert(source, work, _options, *, cancel):
    output = work / "output.webp"
    source.replace(output)
    return SimpleNamespace(path=output, format="webp", validation="local", truncated=False)


async def measure(count):
    source = Source(count)
    process = psutil.Process()
    with TemporaryDirectory(prefix="7tg-streaming-") as tmp:
        root = Path(tmp)
        scheduler = Scheduler(SevenTV(transport=httpx.MockTransport(source)), root, convert_file=fake_convert)
        scheduler.start()
        rss_start = process.memory_info().rss
        peak_rss, peak_files, peak_bytes, peak_reserved = rss_start, 0, 0, scheduler.reserved_bytes
        sent = parts = max_zip = 0
        first_at = first_processed = last_part_count = None
        start = monotonic()

        def sample():
            nonlocal peak_rss, peak_files, peak_bytes, peak_reserved
            sizes = []
            for path in root.rglob("*"):
                try:
                    if path.is_file():
                        sizes.append(path.stat().st_size)
                except FileNotFoundError:
                    continue
            peak_rss = max(peak_rss, process.memory_info().rss)
            peak_files = max(peak_files, len(sizes))
            peak_bytes = max(peak_bytes, sum(sizes))
            peak_reserved = max(peak_reserved, scheduler.reserved_bytes)

        async def monitor():
            while True:
                sample()
                await asyncio.sleep(0.25)

        async def send(file, number, _truncated):
            nonlocal sent, parts, max_zip, first_at, first_processed, last_part_count
            if first_at is None:
                first_at, first_processed = monotonic() - start, job.processed
            if number != parts + 1 or file.size > scheduler.limits.max_archive_bytes:
                raise AssertionError("Unexpected part number or size")
            with ZipFile(file.path) as archive:
                names = archive.namelist()
                n = min(200, count - sent)
                expected = [f"{i + 1:04}-sample-{i}.webp" for i in range(sent, sent + n)]
                if names != ["manifest.txt", *expected] or archive.testzip() is not None:
                    raise AssertionError("Missing, repeated, out-of-order or corrupt archive entries")
            sent += n
            parts += 1
            last_part_count = n
            max_zip = max(max_zip, file.size)
            sample()

        sampler = asyncio.create_task(monitor())
        try:
            job = scheduler.submit(1, 1, SET, send=send)
            result = await job.wait()
            if (sent != count or result.sent_items != count or result.counts["success"] != count
                    or result.delivery != "sent" or job.directory.exists()):
                raise AssertionError(result)
        finally:
            sampler.cancel()
            await asyncio.gather(sampler, return_exceptions=True)
            await scheduler.close()
        remaining = [path.name for path in root.iterdir()]
        assert not any(name.startswith("run-") for name in remaining)
        return {"items": count, "pages": source.pages, "archives": parts, "archived_items": sent,
                "last_archive_items": last_part_count, "first_send_at_seconds": round(first_at, 3),
                "processed_at_first_send": first_processed, "elapsed_seconds": round(monotonic() - start, 3),
                "rss_baseline_bytes": rss_start, "rss_sampled_peak_bytes": peak_rss,
                "spool_sampled_peak_files": peak_files, "spool_sampled_peak_logical_bytes": peak_bytes,
                "peak_reserved_bytes": peak_reserved, "max_zip_bytes": max_zip,
                "remaining_run_directories": 0, "python": platform.python_version(),
                "platform": platform.system(), "page_size": PAGE_SIZE, "fake_output_bytes": len(BODY)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("items", type=int)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.items < 1:
        parser.error("Use a positive sample size")
    report = json.dumps(asyncio.run(measure(args.items)), indent=2)
    if args.output is not None:
        args.output.write_text(report + "\n", encoding="utf-8")
    print(report)


if __name__ == "__main__":
    main()

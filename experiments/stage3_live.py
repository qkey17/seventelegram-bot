"""Read public 7TV metadata and convert selected real emotes without Telegram."""

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fetch_samples import EMOTE, SET
from jobs.scheduler import Scheduler
from seven_tv.api import Page, SevenTV, Target, parse_link

SELECTION = {
    "MaelleW": "01JWGARJEEVEWNW5HVX45N8D6X",
    "paidchatter": "01HFBXR8GG0003CV8WEE0DKACP",
    "BeerCat": "01J21D8BKG0009X8NKB0YNM4BS",
}


class SampleClient(SevenTV):
    selected_set_items = None

    def pages(self, target):
        if target.kind == "set" and self.selected_set_items is not None:
            return self.sampled_set()
        return super().pages(target)

    async def sampled_set(self):
        items = tuple(self.selected_set_items.values())
        yield Page(len(items), items)


async def check() -> dict:
    set_target = parse_link(f"https://7tv.app/emote-sets/{SET}")
    single = parse_link(f"https://7tv.app/emotes/{EMOTE}")
    assert set_target is not None and single is not None
    with TemporaryDirectory() as storage:
        client = SampleClient()
        scheduler = Scheduler(client, Path(storage))
        scheduler.start()
        outputs = {}
        try:
            members = set()
            count = usable = pages = 0
            selected = set(SELECTION.values())
            members_with_sources = {}
            async for page in client.pages(set_target):
                pages += 1
                count += len(page.items)
                usable += sum(item.error is None for item in page.items)
                members.update(item.id for item in page.items if item.id in selected)
                for item in page.items:
                    if item.error is None:
                        members_with_sources.setdefault(item.animated, item)
            if selected != members:
                raise RuntimeError("The live set membership differs from the reviewed sample.")

            def callbacks(target):
                async def send(file, *_):
                    content = file.path.read_bytes()
                    outputs[target.id] = {"sha256": hashlib.sha256(content).hexdigest(),
                                          "output_verified": len(content) == file.size}

                async def finish(result):
                    if result.item is not None and target.id in outputs:
                        outputs[target.id].update(asdict(result.item))

                return {"send": send, "finish": finish}

            jobs = [scheduler.submit(i, i, target, **callbacks(target)) for i, target in enumerate((
                single, *(Target("emote", id_) for id_ in SELECTION.values())
            ), 1)]
            results = await asyncio.gather(*(job.wait() for job in jobs))
            if len(outputs) != 4 or any(result.counts["success"] != 1 for result in results):
                raise RuntimeError(f"One or more sample conversions failed: {results}")
            package_members = []

            async def send_zip(file, part, _truncated):
                assert part == 1
                with ZipFile(file.path) as archive:
                    assert archive.testzip() is None
                    package_members.extend({"name": info.filename, "bytes": info.file_size}
                                           for info in archive.infolist() if info.filename != "manifest.txt")

            client.selected_set_items = members_with_sources
            result = await scheduler.submit(1, 1, set_target, send=send_zip).wait()
            if (result.sent_parts != 1 or result.sent_items != 2
                    or sorted(Path(row["name"]).suffix for row in package_members) != [".webm", ".webp"]):
                raise RuntimeError(f"The paginated metadata did not produce a verified sample ZIP: {result}")
            return {"set_count": count, "set_pages": pages, "usable_metadata": usable,
                    "set_id": SET, "sample_conversions": outputs, "set_sample_zip": package_members,
                    "telegram": "not contacted"}
        finally:
            await scheduler.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    report = json.dumps(asyncio.run(check()), ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report, encoding="utf-8")
    print(json.dumps(json.loads(report), ensure_ascii=True, indent=2))


if __name__ == "__main__":
    main()

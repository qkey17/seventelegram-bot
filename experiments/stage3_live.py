"""Read the provided public 7TV links and convert four selected emotes."""

import argparse
import asyncio
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fetch_samples import EMOTE, SET
from jobs.scheduler import JobResult, Scheduler
from seven_tv.api import SevenTV, Target, parse_link

SELECTION = {
    "MaelleW": "01JWGARJEEVEWNW5HVX45N8D6X",
    "paidchatter": "01HFBXR8GG0003CV8WEE0DKACP",
    "BeerCat": "01J21D8BKG0009X8NKB0YNM4BS",
}


async def check() -> dict:
    set_target = parse_link(f"https://7tv.app/emote-sets/{SET}")
    single = parse_link(f"https://7tv.app/emotes/{EMOTE}")
    assert set_target is not None and single is not None
    with TemporaryDirectory() as storage:
        client = SevenTV()
        scheduler = Scheduler(client, Path(storage))
        scheduler.start()
        outputs = {}
        try:
            entries = await client.fetch(set_target)
            members = {item.id: item for item in entries if item.id is not None}
            if not all(key in members for key in SELECTION.values()):
                raise RuntimeError("The live set membership differs from the reviewed sample.")

            async def deliver(result: JobResult, directory: Path) -> str:
                for item in result.items:
                    if item.filename is not None:
                        content = (directory / item.filename).read_bytes()
                        outputs[result.target.id] = {
                            **asdict(item), "sha256": hashlib.sha256(content).hexdigest(),
                            "output_verified": len(content) == item.bytes,
                        }
                return "checked_locally"

            jobs = [scheduler.submit(i, i, target, deliver=deliver) for i, target in enumerate((
                single, *(Target("emote", id_) for id_ in SELECTION.values())
            ), 1)]
            results = await asyncio.gather(*(job.wait() for job in jobs))
            if len(outputs) != 4 or any(result.counts["success"] != 1 for result in results):
                raise RuntimeError(f"One or more sample conversions failed: {results}")
            return {"set_count": len(entries), "usable_metadata": sum(item.error is None for item in entries),
                    "set_id": SET, "sample_conversions": outputs, "telegram": "not contacted"}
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

"""Download a fixed, public 7TV sample and record its CDN provenance."""

import argparse
import hashlib
import json
import re
import urllib.request
from pathlib import Path

EMOTE = "01G6REDHHR00068806HB3KD81P"
SET = "01M5SXSSG9QE3YT2P21T4HVJGH"
API = "https://api.7tv.app/v3"
CDN = "https://cdn.7tv.app/emote"
MAX_BYTES = 12 * 1024 * 1024
ID = re.compile(r"(?:[0-9a-fA-F]{24}|[0-9A-HJKMNP-TV-Z]{26})")
VARIANT = re.compile(r"[1-4]x\.(?:webp|avif|png|gif)")


def get(url):
    request = urllib.request.Request(url, headers={"User-Agent": "7TG-stage1-review"})
    with urllib.request.urlopen(request, timeout=25) as response:
        if response.geturl() != url:
            raise ValueError(f"Unexpected redirect for {url}")
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"Response exceeds limit: {url}")
    return data


def compact(raw, alias=None):
    return {
        "id": raw["id"],
        "name": raw["name"],
        "alias": alias or raw["name"],
        "animated": raw.get("animated"),
        "host": raw["host"]["url"],
        "files": raw["host"]["files"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("experiments/artifacts"))
    parser.add_argument("--inventory-only", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    urls = {"emote": f"{API}/emotes/{EMOTE}", "set": f"{API}/emote-sets/{SET}"}
    single = compact(json.loads(get(urls["emote"])))
    group = json.loads(get(urls["set"]))
    group_items = [compact(item["data"], item["name"]) for item in group["emotes"] if item.get("data", {}).get("host")]
    inventory = {"api": urls, "set_id": group["id"], "set_count": len(group["emotes"]), "single": single, "set_items": group_items}
    print(f"Single {single['name']}; set has {inventory['set_count']} entries; {len(group_items)} with file metadata.")
    if args.inventory_only:
        (args.output / "inventory.json").write_text(json.dumps(inventory, ensure_ascii=False, indent=2), encoding="utf-8")
        return

    specs = json.loads(Path(__file__).with_name("samples.json").read_text(encoding="utf-8"))
    manifest = {"api": urls, "set_count": inventory["set_count"], "samples": []}
    by_id = {item["id"]: item for item in [*group_items, single]}
    sources = args.output / "sources"
    sources.mkdir(exist_ok=True)
    for spec in specs:
        emote_id = spec["id"]
        if not ID.fullmatch(emote_id):
            raise ValueError(f"Invalid 7TV ID {emote_id}")
        item = by_id[emote_id]
        if not re.fullmatch(r"[a-z0-9_]+", spec["key"]):
            raise ValueError("Invalid local sample name")
        webps = [f for f in item["files"] if f["format"] == "WEBP" and VARIANT.fullmatch(f["name"])]
        legacy = max(webps, key=lambda f: f["size"])["name"]
        wanted = sorted(set([legacy, *spec["variants"]]))
        record = {**spec, **item, "legacy": legacy, "downloaded": {}}
        for variant in wanted:
            if not VARIANT.fullmatch(variant) or not any(v["name"] == variant for v in item["files"]):
                raise ValueError(f"Missing variant {variant} in metadata for {emote_id}")
            url = f"{CDN}/{emote_id}/{variant}"
            local = sources / f"{spec['key']}-{variant}"
            data = get(url)
            local.write_bytes(data)
            record["downloaded"][variant] = {
                "url": url, "file": local.relative_to(args.output).as_posix(),
                "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            }
        manifest["samples"].append(record)
        print(spec["key"], item["name"], legacy, ", ".join(wanted))
    (args.output / "samples-manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()

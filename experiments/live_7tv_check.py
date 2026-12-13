"""Exercise the original 7TV client and downloader without Telegram."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from fetch_samples import EMOTE, SET
from legacy_7tv import CDN_BASE, fetch_emote, fetch_emote_list, get_best_file_info, unwrap_emote
from legacy_downloader import download_file


def main():
    with TemporaryDirectory() as temp:
        item = unwrap_emote(fetch_emote(EMOTE))
        group = fetch_emote_list(SET)
        if item is None or not group or not group.get("emotes"):
            raise SystemExit("Historical 7TV metadata request failed")
        variant = get_best_file_info(item["host"]["files"])["name"]
        output = Path(temp) / "single.webp"
        if not download_file(CDN_BASE.format(id=EMOTE, file=variant), output):
            raise SystemExit("Historical CDN download failed")
        data = output.read_bytes()
        if not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
            raise SystemExit("Downloaded file does not have a WebP signature")
        print(json.dumps({"single": item["name"], "variant": variant, "bytes": len(data),
                          "sha256": hashlib.sha256(data).hexdigest(), "set_count": len(group["emotes"])}))


if __name__ == "__main__":
    main()

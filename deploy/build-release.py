"""Build a reproducible runtime-only archive from an exact Git commit."""

import argparse
import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tarfile

PATHS = (
    "main.py", "config.py", "bot", "jobs", "seven_tv",
    "converter/_process.py", "converter/_render.py", "converter/_timing.py",
    "converter/_vp9.py", "converter/core.py", "deploy/runtime-lock.txt",
    "experiments/recover_spool.py",
    "editor/auth.py", "editor/catalog.py", "editor/preview.py", "editor/production.py",
    "editor/publication.py", "editor/server.py", "editor/telegram_publish.py",
    "editor/validation.py", "editor/workshop.py", "editor/web",
)
MEDIA_PIN = "deploy/compact-media.json"
MAX_COMPACT_ARCHIVE = 4 * 1024**2
MAX_COMPACT_TAR = 8 * 1024**2


def compact_files(revision: str, media: Path | None):
    present = subprocess.check_output(["git", "ls-tree", "--name-only", revision, "--", MEDIA_PIN])
    if not present:
        if media is not None:
            raise ValueError("The reviewed revision does not select compact media")
        return {}
    if media is None:
        raise ValueError("The reviewed revision requires the qualified compact media archive")
    pin_bytes = subprocess.check_output(["git", "show", f"{revision}:{MEDIA_PIN}"])
    pin = json.loads(pin_bytes)
    with media.open("rb") as source:
        compressed = source.read(MAX_COMPACT_ARCHIVE + 1)
    if (len(compressed) > MAX_COMPACT_ARCHIVE or len(compressed) != pin["archive"]["size"]
            or hashlib.sha256(compressed).hexdigest() != pin["archive"]["sha256"]):
        raise ValueError("Qualified media archive hash or size mismatch")
    with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as source:
        raw = source.read(MAX_COMPACT_TAR + 1)
    if len(raw) > MAX_COMPACT_TAR:
        raise ValueError("Expanded compact media archive exceeds limit")
    binaries = {}
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for item in archive:
            if (item.name not in {"bin/ffmpeg", "bin/ffprobe"} or item.name in binaries
                    or not item.isfile() or item.issparse()):
                raise ValueError("Unexpected qualified media archive entry")
            record = pin["tools"][item.name.removeprefix("bin/")]
            if item.size != record["size"]:
                raise ValueError("Qualified media binary size mismatch")
            with archive.extractfile(item) as extracted:
                data = extracted.read()
            if hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise ValueError("Qualified media binary hash mismatch")
            binaries[item.name] = data
    if set(binaries) != {"bin/ffmpeg", "bin/ffprobe"}:
        raise ValueError("Incomplete qualified media archive")
    return {".media/manifest.json": pin_bytes,
            **{f".media/{name}": data for name, data in binaries.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("archive", type=Path)
    parser.add_argument("--media", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.revision):
        parser.error("A full Git commit SHA is required")
    contents = subprocess.check_output(["git", "archive", args.revision, "--", *PATHS])
    media = compact_files(args.revision, args.media)
    with (tarfile.open(fileobj=io.BytesIO(contents)) as source, args.archive.open("xb") as output,
          gzip.GzipFile(fileobj=output, filename="", mode="wb", mtime=0) as compressed,
          tarfile.open(fileobj=compressed, mode="w") as archive):
        for item in source:
            if not (item.isdir() or item.isfile()):
                raise ValueError("Release contains an unsupported entry")
            content = source.extractfile(item) if item.isfile() else None
            if content is not None and item.name.endswith(".sh"):
                script = content.read().replace(b"\r\n", b"\n")
                item.size = len(script)
                content = io.BytesIO(script)
            archive.addfile(item, content)
        for name, data in sorted({**media, "REVISION": (args.revision + "\n").encode("ascii")}.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.startswith(".media/bin/") else 0o644
            archive.addfile(info, io.BytesIO(data))


if __name__ == "__main__":
    main()

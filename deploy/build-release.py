"""Build a reproducible runtime-only archive from an exact Git commit."""

import argparse
import gzip
import io
from pathlib import Path
import re
import subprocess
import tarfile

PATHS = (
    "main.py", "config.py", "bot", "jobs", "seven_tv",
    "converter/_process.py", "converter/_render.py", "converter/_timing.py",
    "converter/_vp9.py", "converter/core.py", "deploy/runtime-lock.txt",
    "experiments/recover_spool.py",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision")
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{40}", args.revision):
        parser.error("A full Git commit SHA is required")
    contents = subprocess.check_output(["git", "archive", args.revision, "--", *PATHS])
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
        info = tarfile.TarInfo("REVISION")
        revision = (args.revision + "\n").encode("ascii")
        info.size = len(revision)
        info.mode = 0o644
        archive.addfile(info, io.BytesIO(revision))


if __name__ == "__main__":
    main()

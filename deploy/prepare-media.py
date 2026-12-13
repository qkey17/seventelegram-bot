"""Verify the pinned Linux archive and stage only the two release-local tools."""

import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import platform
import shutil
import tarfile


def prepare(archive, destination, pin):
    if platform.system() != "Linux" or platform.machine() != pin["architecture"] or os.geteuid() == 0:
        raise ValueError("Prepare the tools as an unprivileged user on the target architecture")
    with archive.open("rb") as source:
        if os.fstat(source.fileno()).st_size != pin["size"] or file_digest(source, "sha256").hexdigest() != pin["sha256"]:
            raise ValueError("Media archive hash or size did not match")
        source.seek(0)
        destination.mkdir(mode=0o755)
        try:
            tools = destination / "bin"
            tools.mkdir()
            expected = {f'{pin["name"]}/bin/{tool}': tools / tool for tool in ("ffmpeg", "ffprobe")}
            with tarfile.open(fileobj=source, mode="r|xz") as package:
                for item in package:
                    target = expected.pop(item.name, None)
                    if target is None:
                        continue
                    if not item.isfile() or item.size != pin["tools"][target.name]:
                        raise ValueError("Unexpected tool archive entry")
                    with package.extractfile(item) as media, target.open("xb") as output:
                        shutil.copyfileobj(media, output)
                    target.chmod(0o755)
                    if not expected:
                        break
            if expected:
                raise ValueError("Media tools are incomplete")
            (destination / "toolchain.json").write_text(json.dumps(pin, indent=2) + "\n", encoding="utf-8")
        except BaseException:
            shutil.rmtree(destination)
            raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    prepare(args.archive, args.destination,
            json.loads(Path(__file__).with_name("media-toolchain.json").read_text(encoding="utf-8")))

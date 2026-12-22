"""Create a deterministic preview payload from a verified local wheelhouse and compact pair."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from tarfile import open as open_tar
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED


ROOT_FILES = ["main.py","config.py","requirements-core.txt","deploy/runtime-lock.txt",
              "deploy/prepare-media.py","deploy/compact-media.json","deploy/media-toolchain.json"]
APP = ("bot","editor","jobs","converter","seven_tv")
SUFFIXES = {".py",".html",".mjs",".css",".svg",".json",".webp",".webm"}


def bundle(output, wheelhouse, media):
    pin=json.loads(Path("deploy/compact-media.json").read_bytes())
    archive=pin["archive"]
    if sha256(media.read_bytes()).hexdigest()!=archive["sha256"]:
        raise ValueError("Unexpected compact media archive digest")
    content={file:Path(file).read_bytes() for file in ROOT_FILES}
    for d in APP:
        for path in Path(d).rglob("*"):
            if path.is_file() and path.suffix in SUFFIXES:
                content[path.as_posix()] = path.read_bytes()
    for path in wheelhouse.glob("*.whl"):
        content["wheels/"+path.name] = path.read_bytes()
    if not any(name.startswith("wheels/") for name in content):
        raise ValueError("Wheelhouse is empty")
    with open_tar(media) as source:
        for name, record in pin["tools"].items():
            data=source.extractfile("bin/"+name).read()
            if sha256(data).hexdigest()!=record["sha256"]:
                raise ValueError("Unexpected compact media executable digest")
            content[".media/bin/"+name]=data
    content[".media/manifest.json"]=json.dumps(pin).encode()
    content[".media/bin/SHA256SUMS"]="".join(info["sha256"]+"  "+name+"\n" for name,info in pin["tools"].items()).encode()
    with ZipFile(output,"x",compression=ZIP_DEFLATED,compresslevel=8) as archive:
        for name, data in sorted(content.items()):
            if Path(name).suffix in {".py",".json",".mjs",".css",".html",".svg",".txt"} or name.endswith("SHA256SUMS"):
                data=data.replace(b"\r\n",b"\n")
            entry=ZipInfo(name,(2026,12,22,0,0,0))
            entry.compress_type=ZIP_DEFLATED
            entry.external_attr=0o100644 << 16
            archive.writestr(entry,data,compresslevel=8)
    print(sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    parser.add_argument("--wheelhouse",type=Path,required=True)
    parser.add_argument("--media",type=Path,required=True)
    args=parser.parse_args()
    bundle(args.output,args.wheelhouse,args.media)

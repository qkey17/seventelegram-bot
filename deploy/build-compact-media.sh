#!/usr/bin/env bash
# Run in the isolated, unprivileged Ubuntu 24.04 amd64 builder.
set -euo pipefail
[[ $# == 2 ]]
test "$(id -u)" -ne 0
test "$(uname -m)" = x86_64
here="$(cd -- "$(dirname -- "$0")" && pwd)"
sources="$(realpath -e -- "$1")"
output="$(realpath -m -- "$2")"
work="$HOME/7tg-ab"
test ! -e "$work" && test ! -e "$output"

case "$(dpkg-query -W -f='${Version}' gcc-13)" in 13.3.0-6ubuntu2~24.04.2) ;; *) exit 1 ;; esac
case "$(dpkg-query -W -f='${Version}' binutils)" in 2.42-4ubuntu2.12) ;; *) exit 1 ;; esac
case "$(dpkg-query -W -f='${Version}' nasm)" in 2.16.01-1build1) ;; *) exit 1 ;; esac
case "$(dpkg-query -W -f='${Version}' libc6-dev)" in 2.39-0ubuntu8.13) ;; *) exit 1 ;; esac
case "$(dpkg-query -W -f='${Version}' libvpx-dev)" in 1.14.0-1ubuntu2.3) ;; *) exit 1 ;; esac
(cd -- "$sources" && sha256sum -c "$here/compact-media-source.sha256")
mkdir -p "$work/build" "$work/compile" "$work/compact/bin"
(cd "$work/build" && dpkg-source -x "$sources/ffmpeg_6.1.1-3ubuntu5.dsc" ffmpeg-6.1.1)
cd "$work/compile"
"$work/build/./ffmpeg-6.1.1/configure" \
    --prefix=/home/ubuntu/7tg-ab/compact \
    --disable-autodetect --disable-everything --disable-network \
    --disable-ffplay --disable-doc --disable-debug --disable-avdevice --disable-postproc \
    --enable-ffmpeg --enable-ffprobe --enable-libvpx \
    --enable-decoder=libvpx_vp9,rawvideo --enable-encoder=libvpx_vp9,rawvideo \
    --enable-demuxer=rawvideo,matroska --enable-muxer=webm,rawvideo \
    --enable-parser=vp9 --enable-bsf=vp9_superframe,vp9_superframe_split,vp9_metadata,null \
    --enable-filter=scale,format,gblur,trim,atrim,null,anull,aformat,fps \
    --enable-protocol=file,pipe --optflags=-O2
make -j2 ffmpeg ffprobe
for tool in ffmpeg ffprobe; do
    strip --strip-unneeded -o "$work/compact/bin/$tool" "$tool"
done
python3 - "$here/compact-media.json" "$work/compact" "$output" <<'PY'
import gzip
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import zlib

pin, install, output = map(Path, sys.argv[1:])
manifest = json.loads(pin.read_text(encoding="ascii"))
archive_pin = manifest["archive"]
if (sys.version.split()[0], zlib.ZLIB_RUNTIME_VERSION) != (archive_pin["python"], archive_pin["zlib"]):
    raise SystemExit("Archive producer does not match the qualified Ubuntu build")
archive = io.BytesIO()
with (gzip.GzipFile(fileobj=archive, filename="", mode="wb", mtime=0) as compressed,
      tarfile.open(fileobj=compressed, mode="w") as tar):
    for tool, tool_pin in sorted(manifest["tools"].items()):
        data = (install / "bin" / tool).read_bytes()
        if len(data) != tool_pin["size"] or hashlib.sha256(data).hexdigest() != tool_pin["sha256"]:
            raise SystemExit(f"Rebuilt {tool} differs from the qualified pair")
        entry = tarfile.TarInfo("bin/" + tool)
        entry.mode = 0o755
        entry.size = len(data)
        tar.addfile(entry, io.BytesIO(data))
data = archive.getvalue()
if len(data) != archive_pin["size"] or hashlib.sha256(data).hexdigest() != archive_pin["sha256"]:
    raise SystemExit("Rebuilt archive differs from the qualified artifact")
with output.open("xb") as stream:
    stream.write(data)
PY

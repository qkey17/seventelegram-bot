import io
from pathlib import Path
import shutil
import stat
import sys
from zipfile import ZipFile, ZIP_DEFLATED, ZipInfo

from PIL import Image

root = Path(sys.argv[1])
root.mkdir(parents=True, exist_ok=True)
demo = Path("editor/web/demo")
folder = root / "picked-folder"
(folder / "sub").mkdir(parents=True, exist_ok=True)
Image.new("RGBA", (100, 100), (30, 60, 190, 130)).save(folder / "standalone.png")
shutil.copyfile(demo / "leaf.webp", folder / "sub/folder.webp")
frames = [Image.new("RGBA", (120, 120), color) for color in ("red", "blue")]
source = io.BytesIO()
frames[0].save(source, "GIF", save_all=True, append_images=frames[1:], duration=100)
with ZipFile(root / "incoming.zip", "w", ZIP_DEFLATED) as archive:
    archive.writestr("images/", b"")
    archive.write(demo / "wave.webm", "images/motion.webm")
    archive.write(demo / "cloud.webp", "images/keep.webp")
    archive.writestr("images/unready.gif", source.getvalue())
    archive.writestr("images/skip.png", b"An excluded entry")
    archive.writestr("README.txt", "Non-media file")
with ZipFile(root / "unsafe.zip", "w") as archive:
    archive.writestr("../escape.png", b"not read")
with ZipFile(root / "unsafe-link.zip", "w") as archive:
    member = ZipInfo("symbolic.webp")
    member.create_system = 3
    member.external_attr = (stat.S_IFLNK | 0o777) << 16
    archive.writestr(member, b"not read")
with ZipFile(root / "unsafe-ratio.zip", "w", ZIP_DEFLATED) as archive:
    archive.writestr("oversize.png", b"0" * 30_000)

"""Research probe for ZIP screening, selected-only work and validated byte pass-through."""
from dataclasses import dataclass
import hashlib
import io
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import stat
import subprocess
import sys
import tempfile
import unicodedata
import zipfile

from PIL import Image, ImageDraw, __version__ as pillow_version

from converter._process import Deadline
from converter._vp9 import decode
from converter.core import Options, convert

MAX_ENTRY = 1_000_000


@dataclass
class Item:
    key: str
    selected: bool
    emojis: list


def screening(archive):
    names=set()
    total=0
    items=archive.infolist()
    if len(items)>32:
        raise ValueError("count")
    for item in items:
        raw=item.orig_filename
        path=PurePosixPath(raw)
        canon=unicodedata.normalize("NFC",raw).casefold()
        mode=(item.external_attr>>16)&0xffff
        if (not raw or path.is_absolute() or PureWindowsPath(raw).drive or "\\" in raw or "\0" in raw
                or any(part in {".","..",""} for part in raw.split("/")) or raw.endswith("/")
                or (stat.S_IFMT(mode) not in {0,stat.S_IFREG}) or canon in names):
            raise ValueError("path_or_type")
        if item.flag_bits&1 or item.compress_type not in {zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED}:
            raise ValueError("method")
        names.add(canon)
        total+=item.file_size
        if item.file_size>MAX_ENTRY or total>2_000_000 or item.file_size>100*max(item.compress_size,1):
            raise ValueError("size")
    return items


def bounded_member(archive, member):
    with archive.open(member) as stream:
        raw=stream.read(MAX_ENTRY+1)
    if len(raw)>MAX_ENTRY or len(raw)!=member.file_size:
        raise ValueError("size")
    return raw


def rejected_archive_cases():
    cases={}
    for label,names,content in (
        ("traversal",["../item.png"],b"x"),
        ("absolute",["/item.png"],b"x"),
        ("drive",["C:/item.png"],b"x"),
        ("case_collision",["same.png","SAME.png"],b"x"),
        ("symlink_type",["item.png"],b"x"),
        ("ratio_limit",["item.png"],b"x"*32768),
    ):
        with io.BytesIO() as handle:
            with zipfile.ZipFile(handle,"w",compression=zipfile.ZIP_DEFLATED) as archive:
                for name in names:
                    if label=="symlink_type":
                        info=zipfile.ZipInfo(name)
                        info.create_system=3
                        info.external_attr=(stat.S_IFLNK|0o777)<<16
                        archive.writestr(info,content)
                    else:
                        archive.writestr(name,content)
            with zipfile.ZipFile(handle) as archive:
                try:
                    screening(archive)
                except ValueError as error:
                    cases[label]=str(error)
                else:
                    raise AssertionError(label)
    return cases


def synthetic(root):
    frames=[]
    for n in range(8):
        frame=Image.new("RGBA",(120,120),(0,0,0,0))
        draw=ImageDraw.Draw(frame)
        draw.ellipse((18+n*7,38,52+n*7,72), fill=(25,142,205,255))
        draw.rectangle((21+n*7,45,27+n*7,55), fill=(250,216,41,255))
        frames.append(frame)
    frames[0].resize((100,100)).save(root/"ready.webp",format="WEBP",lossless=True)
    frames[0].save(root/"source.gif",save_all=True,append_images=frames[1:],
                   duration=100,loop=0,disposal=2,transparency=0)
    converted=convert(root/"source.gif",root,Options())
    assert converted.format=="webm" and converted.has_alpha
    converted.path.replace(root/"ready.webm")
    frames[0].resize((100,100)).save(root/"ready.png",format="PNG")
    return {"webm_bytes":converted.bytes,"profile":converted.profile,"frames":converted.frames,
            "validation":converted.validation,"gif_frames":len(frames)}


def static_eligible(raw):
    if not 0<len(raw)<=65_536:
        return False
    with Image.open(io.BytesIO(raw),formats=("PNG","WEBP","GIF")) as item:
        if item.format not in {"PNG","WEBP"} or item.size!=(100,100) or item.n_frames!=1:
            return False
        item.load()
        return True


def video_eligible(path):
    if not 0<path.stat().st_size<=65_000:
        return False
    result=subprocess.run(["ffprobe","-v","error","-show_streams","-show_format","-of","json",str(path)],
                          capture_output=True,check=True,timeout=5)
    report=json.loads(result.stdout)
    streams=report["streams"]
    from fractions import Fraction
    if len(streams)!=1:
        return False
    s=streams[0]
    rate=Fraction(s["avg_frame_rate"])
    duration=float(report["format"]["duration"])
    if not (s["codec_type"]=="video" and s["codec_name"]=="vp9" and s["profile"]=="Profile 0"
            and (s["width"],s["height"])==(100,100) and 0<rate<=30 and 0<duration<=3
            and "webm" in report["format"]["format_name"].split(",")):
        return False
    # In this trial the fixture has known alpha and a bounded timeline. A
    # production validator must also validate timestamps and the full decoded stream.
    count=round(rate*duration)
    if not 1<=count<=90 or str(s.get("tags",{}).get("alpha_mode"))!="1":
        return False
    frames=decode(path,count,"ffmpeg",Deadline(6,None))
    return bool(frames is not None and (frames[...,3]==0).any() and (frames[...,3]==255).any())


def run(root):
    metadata=synthetic(root)
    source=root/"source.zip"
    with zipfile.ZipFile(source,"w") as archive:
        for name in ("ready.webp","ready.webm","source.gif"):
            archive.write(root/name,arcname=name)
        archive.writestr("excluded.txt",b"ordinary bytes that must not be opened")
    draft=[Item("ready.webm",True,["🙂","✨"]),Item("excluded.txt",False,["🙂"]),
           Item("source.gif",True,["😺"]),Item("ready.webp",True,["🙂"])]
    bulk=["❤️","🫶"]
    for item in draft:
        if item.selected and item.key!="source.gif":
            item.emojis=list(bulk)
    conversions,reads,delivery=[],[],[]
    reused={}
    with zipfile.ZipFile(source) as archive, tempfile.TemporaryDirectory(dir=root,prefix="work-") as area:
        info={item.filename:item for item in screening(archive)}
        staging=Path(area)
        for item in draft:
            if not item.selected:
                continue
            reads.append(item.key)
            raw=bounded_member(archive,info[item.key])
            path=staging/item.key
            path.write_bytes(raw)
            suitable=video_eligible(path) if path.suffix==".webm" else static_eligible(raw)
            if suitable:
                reused[item.key]=hashlib.sha256(raw).hexdigest()
                delivery.append((item.key,raw,item.emojis))
            else:
                conversions.append(item.key)
                result=convert(path,staging,Options())
                delivery.append((path.stem+".webm",result.path.read_bytes(),item.emojis))
    assert reads==["ready.webm","source.gif","ready.webp"] and conversions==["source.gif"]
    output=root/"export.zip"
    with zipfile.ZipFile(output,"w") as archive:
        listing=[]
        for name,data,emojis in delivery:
            archive.writestr(name,data)
            listing.append({"file":name,"emoji_list":emojis})
        archive.writestr("manifest.json",json.dumps({"version":1,"ordered_items":listing},ensure_ascii=False))
    with zipfile.ZipFile(output) as archive:
        assert archive.testzip() is None
        assert archive.namelist()==["ready.webm","source.webm","ready.webp","manifest.json"]
        for name,expected in reused.items():
            assert hashlib.sha256(archive.read(name)).hexdigest()==expected
        assert json.loads(archive.read("manifest.json"))["ordered_items"]==listing
    assert static_eligible((root/"ready.png").read_bytes())
    ffmpeg=subprocess.check_output(["ffmpeg","-version"],text=True).splitlines()[0]
    return {"pillow":pillow_version,"ffmpeg":ffmpeg,"fixtures":metadata,"member_reads":reads,
            "full_conversions":conversions,"unchanged_sha256":reused,"manifest":listing,
            "unsafe_names_and_limits":rejected_archive_cases(),"live_telegram_calls":0}


if __name__=="__main__":
    root=Path(sys.argv[1]).resolve()
    root.mkdir(parents=True,exist_ok=True)
    print(json.dumps(run(root),indent=2,ensure_ascii=True))

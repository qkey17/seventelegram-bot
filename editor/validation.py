"""Strict validation for unchanged emoji bytes."""
from fractions import Fraction
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, UnidentifiedImageError

from converter._process import ConversionError, Deadline
from converter._vp9 import decode

STATIC_LIMIT, VIDEO_LIMIT = 65_536, 65_000


def webm_header(data):
    """Read EBML DocType in its bounded header, before passing input to FFmpeg."""
    def number(start, *, retain_marker=False):
        if start >= len(data) or data[start] == 0:
            raise ValueError("invalid_ebml")
        first = data[start]
        length = 9 - first.bit_length()
        if start + length > len(data) or (retain_marker and length > 4):
            raise ValueError("invalid_ebml")
        value = int.from_bytes(data[start:start + length], "big")
        return (value if retain_marker else value ^ (1 << (7 * length))), start + length

    try:
        kind, offset = number(0, retain_marker=True)
        size, offset = number(offset)
        end = offset + size
        if kind != 0x1A45DFA3 or not 0 < size <= 4096 or end >= len(data):
            return False
        doc_type = None
        while offset < end:
            kind, offset = number(offset, retain_marker=True)
            size, offset = number(offset)
            if offset + size > end:
                return False
            if kind == 0x4282:
                if doc_type is not None:
                    return False
                doc_type = data[offset:offset + size]
            offset += size
        return doc_type == b"webm"
    except ValueError:
        return False


def validate_video(raw, ffmpeg, ffprobe, cancel=None, seconds=8):
    if len(raw) > VIDEO_LIMIT or not webm_header(raw):
        return {"ready": False, "reason": "webm_profile"}
    deadline = Deadline(seconds, cancel)
    with TemporaryDirectory(prefix="7tg-editor-validation-") as tmp:
        directory = Path(tmp)
        source, info = directory / "input.webm", directory / "info.json"
        source.write_bytes(raw)
        result = deadline.run([
            ffprobe, "-v", "error", "-protocol_whitelist", "file,pipe", "-max_alloc", "67108864",
            "-show_streams", "-show_packets", "-show_format", "-show_entries",
            "stream=codec_type,codec_name,profile,width,height,avg_frame_rate,r_frame_rate:"
            "stream_tags=alpha_mode:format=duration:packet=pts_time,stream_index",
            "-of", "json", str(source),
        ], stdout=info)
        if result.returncode or info.stat().st_size > 256 * 1024:
            return {"ready": False, "reason": "invalid_media"}
        try:
            probe = json.loads(info.read_bytes())
            (stream,) = probe["streams"]
            duration = Fraction(probe["format"]["duration"])
            rate = Fraction(stream["avg_frame_rate"] if stream.get("avg_frame_rate") not in (None, "0/0")
                            else stream["r_frame_rate"])
            packets = probe["packets"]
            points = [Fraction(packet["pts_time"]) for packet in packets]
            alpha = stream.get("tags", {}).get("alpha_mode")
            valid = (
                stream["codec_type"] == "video" and stream["codec_name"] == "vp9"
                and stream["profile"] == "Profile 0" and (stream["width"], stream["height"]) == (100, 100)
                and 0 < duration <= 3 and 0 < rate <= 30 and 1 <= len(points) <= 90
                and abs(duration - len(points) / rate) <= Fraction(2, 1000)
                and all(abs(pts - index / rate) <= Fraction(11, 10000) for index, pts in enumerate(points))
                and len({packet["stream_index"] for packet in packets}) == 1
                and alpha in (None, "0", "1")
            )
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            valid = False
        if not valid:
            return {"ready": False, "reason": "webm_profile"}
        frames = decode(source, len(points), ffmpeg, deadline)
        if alpha == "1" and not bool((frames[..., 3] < 255).any()):
            return {"ready": False, "reason": "invalid_alpha"}
        return {"ready": True, "format": "webm", "width": 100, "height": 100,
                "frames": len(points), "durationMs": round(float(duration) * 1000, 3),
                "alpha": bool((frames[..., 3] < 255).any())}


def validate(raw, ffmpeg="ffmpeg", ffprobe="ffprobe", *, cancel=None, seconds=8):
    if raw.startswith(b"\x1aE\xdf\xa3"):
        try:
            return validate_video(raw, ffmpeg, ffprobe, cancel, seconds)
        except FileNotFoundError:
            return {"ready": False, "reason": "ffmpeg_missing"}
        except (ConversionError, OSError):
            return {"ready": False, "reason": "invalid_media"}
    if len(raw) > STATIC_LIMIT:
        return {"ready": False, "reason": "oversize"}
    try:
        with Image.open(io.BytesIO(raw), formats=("PNG", "WEBP")) as image:
            if image.size != (100, 100) or getattr(image, "n_frames", 1) != 1:
                return {"ready": False, "reason": "needs_conversion"}
            image.verify()
        with Image.open(io.BytesIO(raw), formats=("PNG", "WEBP")) as image:
            image.load()
            alpha = image.convert("RGBA").getchannel("A").getextrema()[0] < 255
            return {"ready": True, "format": image.format.lower(), "width": 100, "height": 100,
                    "frames": 1, "alpha": alpha}
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError):
        return {"ready": False, "reason": "invalid_media"}

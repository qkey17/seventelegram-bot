"""Private subprocess for decoding untrusted raster files and resizing frames."""

from contextlib import contextmanager
from io import BytesIO
import json
from math import isfinite
import os
from pathlib import Path
import stat
import sys
import warnings

from converter._process import ConversionError
from converter._timing import grids, select_window

FORMATS = ("WEBP", "PNG", "AVIF", "GIF")
SIDE = 100
FRAME_BYTES = SIDE * SIDE * 4


def input_bytes(source: Path, limit: int) -> bytes:
    if not stat.S_ISREG(source.stat().st_mode):
        raise ConversionError("invalid_input", "Source must be a regular local file.")
    with os.fdopen(os.open(source, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)), "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ConversionError("invalid_input", "Source must be a regular local file.")
        if info.st_size > limit:
            raise ConversionError("input_limit", "Compressed input exceeds its byte limit.")
        data = f.read(limit + 1)
    if len(data) > limit:
        raise ConversionError("input_limit", "Compressed input exceeds its byte limit.")
    return data


def webp_delays(data: bytes) -> list[int]:
    # ANMF stores the presentation delay as a little-endian 24-bit value.
    # This avoids walking (and decoding) the tail of a long animated WebP.
    end = int.from_bytes(data[4:8], "little") + 8
    if end != len(data):
        raise ConversionError("invalid_input", "Invalid WebP container length.")
    delays = []
    offset = 12
    while offset + 8 <= end:
        length = int.from_bytes(data[offset + 4:offset + 8], "little")
        body = offset + 8
        next_offset = body + length + (length & 1)
        if next_offset > end:
            raise ConversionError("invalid_input", "Truncated WebP chunk.")
        if data[offset:offset + 4] == b"ANMF":
            if length < 16:
                raise ConversionError("invalid_input", "Incomplete WebP animation frame.")
            delays.append(max(1, int.from_bytes(data[body + 12:body + 15], "little")))
        offset = next_offset
    if offset != end:
        raise ConversionError("invalid_input", "Incomplete WebP container.")
    return delays


@contextmanager
def open_source(data):
    from PIL import Image

    with Image.open(BytesIO(data), formats=FORMATS) as image:
        yield image


class Fit:
    """Apply ICC where available and resize premultiplied linear RGB and alpha."""

    def __init__(self, source):
        import numpy as np
        from PIL import ImageCms

        self.np = np
        srgb = np.arange(256, dtype=np.float32) / 255
        self.linear = np.where(srgb <= 0.04045, srgb / 12.92, ((srgb + 0.055) / 1.055) ** 2.4)
        profile = source.info.get("icc_profile")
        self.transform = None
        self.gray_profile = False
        if profile:
            if len(profile) > 256 * 1024:
                raise ConversionError("input_limit", "Embedded color profile is too large.")
            embedded = ImageCms.getOpenProfile(BytesIO(profile))
            self.gray_profile = embedded.profile.xcolor_space.strip() == "GRAY"
            self.transform = ImageCms.buildTransform(
                embedded, ImageCms.createProfile("sRGB"), "L" if self.gray_profile else "RGB", "RGB"
            )

    def __call__(self, source):
        from PIL import Image, ImageCms, ImageOps

        np = self.np
        frame = ImageOps.exif_transpose(source).convert("RGBA")
        if self.transform is not None:
            rgb = frame.convert("L" if self.gray_profile else "RGB")
            rgb = ImageCms.applyTransform(rgb, self.transform)
            rgb.putalpha(frame.getchannel("A"))
            frame = rgb
        width, height = frame.size
        scale = SIDE / max(width, height)
        size = (max(1, round(width * scale)), max(1, round(height * scale)))
        if size != frame.size:
            rgba = np.asarray(frame)
            alpha = rgba[..., 3].astype(np.float32) / 255

            def resize(plane):
                return np.clip(np.asarray(Image.fromarray(plane).resize(size, Image.Resampling.LANCZOS)), 0, 1)

            opacity = resize(alpha)
            pixels = np.empty((size[1], size[0], 4), dtype=np.uint8)
            pixels[..., 3] = np.rint(opacity * 255)
            for channel in range(3):
                premultiplied = resize(self.linear[rgba[..., channel]] * alpha)
                linear = np.divide(premultiplied, opacity, out=np.zeros_like(opacity), where=opacity > 1e-6)
                linear = np.clip(linear, 0, 1)
                srgb = np.where(linear <= 0.0031308, 12.92 * linear, 1.055 * linear ** (1 / 2.4) - 0.055)
                pixels[..., channel] = np.rint(srgb * 255)
            frame = Image.fromarray(pixels)
        canvas = Image.new("RGBA", (SIDE, SIDE))
        canvas.paste(frame, ((SIDE - size[0]) // 2, (SIDE - size[1]) // 2))
        return canvas


def source_delays(data, image, offset, count, limit):
    if image.format == "WEBP":
        delays = webp_delays(data)
        if len(delays) != count:
            raise ConversionError("invalid_input", "WebP frame metadata is inconsistent.")
        return delays
    delays = []
    elapsed = 0
    for i in range(offset, offset + count):
        image.seek(i)
        image.load()
        duration = float(image.info.get("duration", 100))
        if not isfinite(duration) or not 0 <= duration <= limit:
            raise ConversionError("input_limit", "Invalid or excessive source frame duration.")
        delay = max(1, round(duration))
        delays.append(delay)
        elapsed += delay
        if elapsed > limit:
            raise ConversionError("input_limit", "Source animation exceeds its duration limit.")
    return delays


def render(source, scratch, limits):
    from PIL import AvifImagePlugin, Image, PngImagePlugin

    AvifImagePlugin.DEFAULT_MAX_THREADS = 1
    PngImagePlugin.MAX_TEXT_CHUNK = 1024 * 1024
    PngImagePlugin.MAX_TEXT_MEMORY = 2 * 1024 * 1024
    Image.MAX_IMAGE_PIXELS = limits["max_pixels"]
    warnings.simplefilter("error", Image.DecompressionBombWarning)
    data = input_bytes(source, limits["max_input_bytes"])
    with open_source(data) as image:
        width, height = image.size
        pixels = width * height
        count = getattr(image, "n_frames", 1)
        offset = int(image.info.get("default_image", False))  # APNG poster is outside its animation
        if (pixels > limits["max_pixels"] or max(width, height) > limits["max_side"]
                or count > limits["max_frames"] or pixels * count > limits["max_decode_pixels"]):
            raise ConversionError("input_limit", "Source dimensions or total frame pixels exceed a limit.")
        source_info = {"format": image.format, "width": width, "height": height, "frames": count - offset}
        fit = Fit(image)
        if count - offset == 1:
            image.seek(offset)
            fitted = fit(image)
            (scratch / "static.rgba").write_bytes(fitted.tobytes())
            if limits["static_format"] == "png":
                fitted.save(scratch / "static.png", optimize=True)
            else:
                fitted.save(scratch / "static.webp", lossless=True, exact=True, quality=80, method=4)
            return {"source": source_info, "duration_ms": 0}

        delays = source_delays(data, image, offset, count - offset, limits["max_source_duration_ms"])
        total = sum(delays)
        if total > limits["max_source_duration_ms"]:
            raise ConversionError("input_limit", "Source animation exceeds its duration limit.")
        window = select_window(total)
        plans = grids(delays, window)
        needed = sorted({index for plan in plans for index in plan.indices})
        # A second decoding pass is needed only for formats whose delays Pillow
        # exposes on load. Count every source canvas visited in both passes.
        canvases = (0 if image.format == "WEBP" else count) + needed[-1] + 1 + offset
        if canvases * pixels > limits["max_decode_pixels"]:
            raise ConversionError("input_limit", "Source exceeds the decoding pixel budget.")
        if len(needed) * FRAME_BYTES > limits["max_frame_bytes"]:
            raise ConversionError("input_limit", "Resized frames exceed the intermediate byte limit.")
        with open_source(data) as decoding, (scratch / "frames.rgba").open("wb") as frames:
            for index in needed:
                decoding.seek(index + offset)
                frames.write(fit(decoding).tobytes())
        positions = {index: position for position, index in enumerate(needed)}
        return {
            "source": source_info, "duration_ms": total, "window": [window.start_ms, window.end_ms],
            "grids": [{"rate": str(plan.rate), "indices": [positions[i] for i in plan.indices]}
                      for plan in plans],
        }


def main():
    source, scratch = map(Path, sys.argv[1:3])
    limits = json.loads(sys.argv[3])
    if sys.platform.startswith("linux"):
        import resource

        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        cap = 320 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (cap if hard < 0 else min(cap, hard), hard))
    from PIL import Image, ImageCms

    try:
        result = render(source, scratch, limits)
    except ConversionError as exc:
        result = {"error": exc.code, "message": str(exc)}
    except (Image.DecompressionBombError, Image.DecompressionBombWarning, MemoryError):
        result = {"error": "input_limit", "message": "Image exceeds the decoder resource limits."}
    except (OSError, ValueError, TypeError, EOFError, SyntaxError, OverflowError, ImageCms.PyCMSError):
        result = {"error": "invalid_input", "message": "Source is missing, damaged, or unsupported."}
    print(json.dumps(result))


if __name__ == "__main__":
    main()

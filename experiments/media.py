"""Media operations for the Stage 1 benchmark."""

from bisect import bisect_right
from dataclasses import dataclass
from fractions import Fraction
from itertools import accumulate
import json
import math
import subprocess

import numpy as np
from PIL import Image, ImageCms

SIDE = 100
VIDEO_LIMIT = 256 * 1024
VIDEO_TARGET = 250_000
MAX_DURATION = 3000


@dataclass
class Clip:
    frames: list[Image.Image]
    durations: list[float]

    @property
    def duration(self):
        return sum(self.durations)

    def at(self, times):
        ends = list(accumulate(self.durations))
        return [self.frames[min(bisect_right(ends, time), len(self.frames) - 1)] for time in times]


def run(*cmd, input=None):
    return subprocess.run(cmd, input=input, capture_output=True, check=True, timeout=45).stdout


def load_image(path, max_ms=MAX_DURATION):
    frames = []
    durations = []
    with Image.open(path) as im:
        icc = im.info.get("icc_profile")
        transform = None
        if icc:
            import io
            transform = ImageCms.buildTransformFromOpenProfiles(
                io.BytesIO(icc), ImageCms.createProfile("sRGB"), "RGB", "RGB"
            )
        total = 0
        for i in range(im.n_frames):
            im.seek(i)
            frame = im.convert("RGBA")
            if transform:
                rgb = ImageCms.applyTransform(frame.convert("RGB"), transform)
                rgb.putalpha(frame.getchannel("A"))
                frame = rgb
            ms = max(1, int(im.info.get("duration") or 100)) if im.n_frames > 1 else 0
            frames.append(frame)
            durations.append(ms)
            total += ms
            if total >= max_ms:
                break
    return Clip(frames, durations)


def to_linear(value):
    return np.where(value <= 0.04045, value / 12.92, ((value + 0.055) / 1.055) ** 2.4)


def from_linear(value):
    return np.where(value <= 0.0031308, value * 12.92, 1.055 * value ** (1 / 2.4) - 0.055)


def fit(frame, method="lanczos"):
    width, height = frame.size
    factor = SIDE / max(width, height)
    size = (max(1, round(width * factor)), max(1, round(height * factor)))
    if method == "linear":
        rgba = np.asarray(frame, dtype=np.float32) / 255
        rgb = to_linear(rgba[..., :3]) * rgba[..., 3:4]
        channels = np.dstack((rgb, rgba[..., 3]))
        scaled = np.clip(np.stack([
            np.asarray(Image.fromarray(channels[..., c]).resize(size, Image.Resampling.LANCZOS))
            for c in range(4)
        ], axis=-1), 0, 1)
        alpha = scaled[..., 3:4]
        rgb = np.divide(scaled[..., :3], alpha, out=np.zeros_like(scaled[..., :3]), where=alpha > 1e-6)
        pixels = np.concatenate((from_linear(np.clip(rgb, 0, 1)), alpha), axis=-1)
        result = Image.fromarray(np.round(255 * pixels).astype(np.uint8))
    else:
        filter_ = {
            "lanczos": Image.Resampling.LANCZOS,
            "bilinear": Image.Resampling.BILINEAR,
            "nearest": Image.Resampling.NEAREST,
        }[method]
        result = frame.resize(size, filter_)
    canvas = Image.new("RGBA", (SIDE, SIDE))
    canvas.paste(result, ((SIDE - size[0]) // 2, (SIDE - size[1]) // 2))
    return canvas


def resized(clip, method="lanczos"):
    return Clip([fit(frame, method) for frame in clip.frames], clip.durations)


def frame_grid(duration, fps):
    count = max(1, math.floor(duration * fps / 1000))
    rate = min(Fraction(fps), Fraction(count * 1000, max(1, round(duration)))).limit_denominator(10000)
    return ([(index + 0.5) * duration / count for index in range(count)], rate)


def encode_video(data, rate, path, crf, speed=4):
    run(
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "rawvideo", "-pixel_format", "rgba",
        "-video_size", f"{SIDE}x{SIDE}", "-framerate", str(rate), "-i", "pipe:0",
        "-filter_threads", "1", "-vf", "scale=out_color_matrix=bt709,format=yuva420p",
        "-an", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-colorspace", "bt709",
        "-b:v", "0", "-crf", str(crf), "-threads", "1", "-deadline", "good",
        "-cpu-used", str(speed), "-auto-alt-ref", "0", str(path), input=data,
    )


def probe_video(path):
    data = json.loads(run(
        "ffprobe", "-v", "error", "-select_streams", "v:0", "-show_streams", "-show_format",
        "-show_frames", "-show_entries",
        "stream=codec_name,width,height,r_frame_rate,avg_frame_rate:stream_tags=alpha_mode:"
        "format=duration,format_name,nb_streams:frame=best_effort_timestamp_time,pkt_duration_time,duration_time",
        "-of", "json", str(path),
    ))
    stream = data["streams"][0]
    width, height = stream["width"], stream["height"]
    fmt = data["format"]
    duration = float(fmt["duration"]) * 1000
    timestamps = [1000 * float(frame["best_effort_timestamp_time"]) for frame in data["frames"]]
    ends = [*timestamps[1:], duration]
    raw = run("ffmpeg", "-hide_banner", "-loglevel", "error", "-c:v", "libvpx-vp9",
              "-i", str(path), "-map", "0:v:0", "-fps_mode", "passthrough",
              "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1")
    stride = width * height * 4
    if len(raw) != stride * len(timestamps):
        raise ValueError("Decoded frame count disagrees with ffprobe")
    frames = [Image.frombytes("RGBA", (width, height), raw[i:i + stride])
              for i in range(0, len(raw), stride)]
    # A smaller canvas is invalid. Center it without rescaling for comparison.
    if (width, height) != (SIDE, SIDE):
        padded = []
        for frame in frames:
            canvas = Image.new("RGBA", (SIDE, SIDE))
            canvas.paste(frame, ((SIDE - width) // 2, (SIDE - height) // 2))
            padded.append(canvas)
        frames = padded
    clip = Clip(frames, [end - start for start, end in zip(timestamps, ends)])
    deltas = np.diff(timestamps)
    declared_fps = float(Fraction(stream["avg_frame_rate"] if stream["avg_frame_rate"] != "0/0" else stream["r_frame_rate"]))
    return clip, {
        "width": width, "height": height, "codec": stream["codec_name"],
        "duration_ms": duration, "fps": round(declared_fps, 4), "frames": len(frames),
        "shortest_frame_step_ms": round(float(deltas.min()), 3) if len(deltas) else None,
        "streams": fmt["nb_streams"], "alpha_flag": stream.get("tags", {}).get("alpha_mode") == "1",
        "container": fmt["format_name"],
    }


def metrics(reference, candidate, horizon, temporal=True):
    count = max(1, math.ceil(horizon * 0.06)) if temporal else 1
    times = [(i + 0.5) * horizon / count for i in range(count)]
    ref = np.asarray([np.asarray(frame) for frame in reference.at(times)], dtype=np.float32)
    out = np.asarray([np.asarray(frame) for frame in candidate.at(times)], dtype=np.float32)
    ra = ref[..., 3] / 255
    oa = out[..., 3] / 255
    mask = (ra > 1 / 255) | (oa > 1 / 255)
    silhouette = (ra >= 0.5) | (oa >= 0.5)
    both = (ra >= 0.5) & (oa >= 0.5)
    composites = []
    for gray in (24, 244):
        ref_rgb = ref[..., :3] * ra[..., None] + gray * (1 - ra[..., None])
        out_rgb = out[..., :3] * oa[..., None] + gray * (1 - oa[..., None])
        diff = (ref_rgb - out_rgb)[mask]
        composites.append(float(np.abs(diff).mean()) if diff.size else 0)
    hashes = {frame.tobytes() for frame in candidate.frames}
    return {
        "mae_dark": round(composites[0], 3), "mae_light": round(composites[1], 3),
        "mae_alpha": round(float(np.abs(ra - oa)[mask].mean() * 255), 3) if mask.any() else 0,
        "mae_visible_rgb": round(float(np.abs(ref[..., :3] - out[..., :3])[both].mean()), 3) if both.any() else None,
        "alpha_iou": round(float(both.sum() / silhouette.sum()), 4) if silhouette.any() else 1,
        "alpha_min": int(out[..., 3].min()), "alpha_max": int(out[..., 3].max()),
        "alpha_partial_pct": round(float(((oa > 0) & (oa < 1)).mean() * 100), 3),
        "unique_frames": len(hashes),
    }


def full_duration(path):
    with Image.open(path) as im:
        if im.n_frames == 1:
            return 0, 1, im.size
        total = 0
        for index in range(im.n_frames):
            im.seek(index)
            im.load()
            total += max(1, int(im.info.get("duration") or 100))
        return total, im.n_frames, im.size

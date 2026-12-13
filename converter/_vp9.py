"""Bounded VP9 encoding, quality selection and local media verification."""

from dataclasses import asdict, dataclass
from fractions import Fraction
import json
from math import ceil, log2
from pathlib import Path

import numpy as np

from converter._process import ConversionError, Deadline, conversion_stage
from converter._render import FRAME_BYTES, SIDE
from converter._timing import MAX_DURATION_MS, MAX_FPS

MAX_ENCODE_BYTES = 1024 * 1024
REFINEMENT_RESERVE = 0.75
FFMPEG_LIMITS = ["-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                 "-max_alloc", "67108864", "-filter_threads", "1", "-filter_complex_threads", "1"]


@dataclass(frozen=True)
class Quality:
    dark_mae: float
    light_mae: float
    alpha_mae: float

    @property
    def score(self) -> float:
        return (self.dark_mae + self.light_mae) / 2 + self.alpha_mae * 0.25


@dataclass(frozen=True)
class EncodeAttempt:
    crf: int
    fps: str
    bytes: int
    status: str
    quality: Quality | None = None
    stage: str | None = None
    code: str | None = None
    cpu_used: int = 4
    smooth_color: bool = False
    sampling: str = "420"

    @property
    def profile(self) -> str:
        return "Profile 1" if self.sampling == "444" else "Profile 0"


@dataclass(frozen=True)
class Complexity:
    detail: float
    motion: float
    partial_alpha: float
    chroma_range: float


def rgba(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype=np.uint8).reshape((-1, SIDE, SIDE, 4))


def quality(reference: np.ndarray, candidate: np.ndarray, deadline: Deadline) -> Quality:
    dark = light = alpha = 0.0
    visible = 0
    for original, decoded in zip(reference, candidate, strict=True):
        deadline.check()
        oa = original[..., 3].astype(np.float32) / 255
        da = decoded[..., 3].astype(np.float32) / 255
        mask = (oa > 1 / 255) | (da > 1 / 255)
        visible += int(mask.sum())
        delta = (oa - da)[mask]
        rgb = original[..., :3][mask] * oa[mask, None] - decoded[..., :3][mask] * da[mask, None]
        dark += float(np.abs(rgb - 24 * delta[:, None]).sum()) / 3
        light += float(np.abs(rgb - 244 * delta[:, None]).sum()) / 3
        alpha += float(np.abs(delta).sum()) * 255
    divisor = max(1, visible)
    return Quality(round(dark / divisor, 4), round(light / divisor, 4), round(alpha / divisor, 4))


def complexity(frames: np.ndarray) -> Complexity:
    stride = max(1, len(frames) // 12)
    sample = frames[::stride].astype(np.float32)
    alpha = sample[..., 3] / 255
    gray = sample[..., :3].mean(axis=-1) * alpha + 96 * (1 - alpha)
    detail = np.abs(np.diff(gray, axis=1)).mean() + np.abs(np.diff(gray, axis=2)).mean()
    motion = np.abs(np.diff(gray, axis=0)).mean() / stride if len(gray) > 1 else 0
    partial = ((alpha > 0) & (alpha < 1)).mean()
    chroma = (np.ptp(sample[..., :3], axis=-1) * alpha).sum() / max(1, alpha.sum())
    return Complexity(round(float(detail), 4), round(float(motion), 4), round(float(partial), 4),
                      round(float(chroma), 4))


def alpha_matches(reference: np.ndarray, candidate: np.ndarray, deadline: Deadline) -> bool:
    # Check the actual decoded plane at each timestamp, including transparent
    # bars, semitransparent content and sources that become fully transparent.
    for expected, observed in zip(reference[..., 3], candidate[..., 3], strict=True):
        deadline.check()
        if expected.min() < 255 and observed.min() == 255:
            return False
        if expected.max() >= 16 and observed.max() < 8:
            return False
        difference = np.abs(expected.astype(np.int16) - observed)
        active = (expected > 0) | (observed > 0)
        if active.any() and float(difference[active].mean()) > 8:
            return False
        if (difference > 32).sum() > max(4, expected.size // 100):
            return False
    return True


def encode(path, raw, rate, crf, has_alpha, ffmpeg, deadline, *, cpu_used=4, smooth_color=False, sampling="420"):
    pixel_format = f"{'yuva' if has_alpha else 'yuv'}{sampling}p"
    strict = ["-strict", "experimental"] if sampling == "444" and has_alpha else []
    filters = f"scale=out_color_matrix=bt709,format={pixel_format}"
    if smooth_color:
        filters += ",gblur=sigma=0.6:planes=7"
    process = deadline.run([
        ffmpeg, *FFMPEG_LIMITS, "-f", "rawvideo", "-pixel_format", "rgba", "-video_size", "100x100",
        "-framerate", str(rate), "-threads", "1", "-i", "pipe:0",
        "-vf", filters,
        "-map", "0:v:0", "-an", "-sn", "-dn", "-c:v", "libvpx-vp9", "-pix_fmt", pixel_format,
        "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "iec61966-2-1",
        "-color_range", "tv", "-b:v", "0", "-crf", str(crf), "-threads", "1",
        "-deadline", "good", "-cpu-used", str(cpu_used), "-auto-alt-ref", "0", "-map_metadata", "-1",
        "-fflags", "+bitexact", "-fs", str(MAX_ENCODE_BYTES), *strict, str(path),
    ], stdin=raw)
    if process.returncode != 0 or not path.is_file() or path.stat().st_size == 0:
        raise ConversionError("encode_failed", "FFmpeg could not encode VP9. Check libvpx-vp9 support.")
    return path.stat().st_size


def decode(path, count, ffmpeg, deadline):
    process = deadline.run([
        ffmpeg, *FFMPEG_LIMITS, "-xerror", "-err_detect", "explode", "-c:v", "libvpx-vp9",
        "-threads", "1", "-i", str(path), "-map", "0:v:0", "-frames:v", str(count + 1),
        "-fps_mode", "passthrough", "-c:v", "rawvideo", "-threads", "1",
        "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1",
    ], receive=True)
    if process.returncode != 0 or len(process.stdout or b"") != count * FRAME_BYTES:
        raise ConversionError("invalid_output", "VP9 output did not decode to the complete expected frame sequence.")
    return rgba(process.stdout)


def probe(path, rate, count, expected_alpha, target_duration, ffprobe, deadline, *, expected_profile="Profile 0"):
    probe_path = path.with_suffix(".probe.json")
    process = deadline.run([
        ffprobe, "-v", "error", "-max_alloc", "67108864", "-show_packets", "-show_streams",
        "-show_format", "-show_entries",
        "stream=codec_type,codec_name,profile,width,height,avg_frame_rate,r_frame_rate:stream_tags=alpha_mode:"
        "format=format_name,duration:packet=pts_time,stream_index", "-of", "json", str(path),
    ], stdout=probe_path)
    if process.returncode or probe_path.stat().st_size > 256 * 1024:
        raise ConversionError("invalid_output", "ffprobe could not inspect the converted WebM.")
    try:
        data = json.loads(probe_path.read_bytes())
        (stream,) = data["streams"]
        fmt = data["format"]
        packets = data["packets"]
        fps = Fraction(stream["avg_frame_rate"] if stream.get("avg_frame_rate") not in (None, "0/0")
                       else stream["r_frame_rate"])
        duration_ms = float(fmt["duration"]) * 1000
        points = [float(packet["pts_time"]) * 1000 for packet in packets]
        expected_duration = max(target_duration, float(count * 1000 / rate))
        valid = (
            "webm" in fmt["format_name"].split(",") and stream["codec_type"] == "video"
            and stream["codec_name"] == "vp9" and stream["profile"] == expected_profile
            and (stream["width"], stream["height"]) == (SIDE, SIDE)
            and 0 < fps <= MAX_FPS and abs(fps - rate) < 0.03 and 0 < duration_ms <= MAX_DURATION_MS
            and abs(duration_ms - expected_duration) <= 2 and len(points) == count
            and all(abs(point - float(index * 1000 / rate)) <= 1 for index, point in enumerate(points))
            and (not expected_alpha or stream.get("tags", {}).get("alpha_mode") == "1")
        )
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        valid = False
    if not valid:
        raise ConversionError("invalid_output", "WebM format, VP9 profile, alpha or packet timing did not meet the constraints.")
    return round(duration_ms, 3), str(fps)


@dataclass(frozen=True)
class Candidate:
    path: Path
    attempt: EncodeAttempt
    frame_count: int
    has_alpha: bool
    duration_ms: float
    fps: str


def _trial(path, raw, rate, crf, frames, primary, alpha, budget, ffmpeg, deadline, *, smooth_color=False,
           sampling="420"):
    cpu_used = 2 if smooth_color or frames is not primary else 4
    tuning = {"cpu_used": cpu_used, "smooth_color": smooth_color, "sampling": sampling}
    with conversion_stage("vp9_encode"):
        size = encode(path, raw, rate, crf, alpha, ffmpeg, deadline, **tuning)
    if size > budget:
        return EncodeAttempt(crf, str(rate), size, "over_budget", **tuning)
    with conversion_stage("vp9_decode"):
        rendered = decode(path, len(frames), ffmpeg, deadline)
    with conversion_stage("output_validation"):
        if not alpha_matches(frames, rendered, deadline):
            return EncodeAttempt(crf, str(rate), size, "invalid_alpha", **tuning)
    with conversion_stage("quality_scoring"):
        # Score held frames on the primary cadence when fitting the size limit
        # required a lower cadence.
        aligned = rendered if frames is primary else rendered[
            (np.arange(len(primary)) * 2 + 1) * len(rendered) // (2 * len(primary))
        ]
        score = quality(primary, aligned, deadline)
    return EncodeAttempt(crf, str(rate), size, "eligible", score, **tuning)


def _between(over: EncodeAttempt, fit: EncodeAttempt, budget: int) -> int | None:
    """Estimate an untried CRF by interpolating log size within this cadence."""
    low, high = over.crf, fit.crf
    if high - low < 2:
        return None
    fraction = log2(over.bytes / budget) / log2(over.bytes / fit.bytes)
    return min(high - 1, max(low + 1, ceil(low + (high - low) * fraction)))


def choose(scratch, frame_store, plans, budget, max_attempts, ffmpeg, ffprobe, duration, deadline,
           *, adaptive_color=False):
    primary = frame_store[plans[0]["indices"]]
    stats = complexity(primary)
    attempts: list[EncodeAttempt] = []
    best: Candidate | None = None
    over: EncodeAttempt | None = None
    fit: EncodeAttempt | None = None
    crf, grid = 18, 0
    reason = "attempt_limit"
    smooth_color = False
    sampling = "420"
    profile_retry = False
    active_grid = None
    raw = scratch / "encode.rgba"
    for index in range(max_attempts):
        plan = plans[grid]
        rate = Fraction(plan["rate"])
        rescue = (best is None and index == max_attempts - 1 and len(attempts) >= 4
                  and attempts[0].bytes > 4 * budget and attempts[-1].status == "invalid_alpha"
                  and len(primary) >= 20)
        candidate_deadline = deadline if best is None else deadline.before_cleanup(REFINEMENT_RESERVE)
        path = scratch / f"trial-{index}.webm"
        try:
            if rescue or grid != active_grid:
                with conversion_stage("frame_preparation"):
                    candidate_deadline.check()
                    if rescue:
                        # After a large miss and decoded alpha failure, spend the last
                        # trial on fewer frames at a safer quantizer. Color filtering
                        # leaves the input alpha plane intact.
                        count = round(len(primary) * 0.6)
                        frames = primary[(2 * np.arange(count) + 1) * len(primary) // (2 * count)]
                        rate = Fraction(count * 1000, min(duration, MAX_DURATION_MS - 1))
                        crf, smooth_color = 44, True
                    else:
                        frames = primary if grid == 0 else frame_store[plan["indices"]]
                    has_alpha = bool((frames[..., 3] < 255).any())
                    with raw.open("wb") as stream:
                        frames.tofile(stream)
                    active_grid = grid
            attempt = _trial(path, raw, rate, crf, frames, primary, has_alpha, budget, ffmpeg, candidate_deadline,
                             smooth_color=smooth_color, sampling=sampling)
            if attempt.quality is not None:
                gain = None if best is None else best.attempt.quality.score - attempt.quality.score
                if gain is None or gain >= max(0.18, best.attempt.quality.score * 0.04):
                    with conversion_stage("output_validation"):
                        measured_ms, fps = probe(path, rate, len(frames), has_alpha, duration, ffprobe,
                                                 candidate_deadline, expected_profile=attempt.profile)
                    if best is not None:
                        best.path.unlink()
                    best = Candidate(path, attempt, len(frames), has_alpha, measured_ms, fps)
                else:
                    reason = "diminishing_returns"
                    attempts.append(attempt)
                    path.unlink()
                    break
        except ConversionError as exc:
            if best is None or exc.code not in {"timeout", "invalid_output", "encode_failed"}:
                raise
            # Deadline.run has already reaped its process. The hard deadline and
            # cancellation still apply, and only a completely verified file survives.
            deadline.check()
            reason = "refinement_timeout" if exc.code == "timeout" else "refinement_invalid"
            attempts.append(EncodeAttempt(crf, str(rate), path.stat().st_size if path.exists() else 0,
                                          reason, stage=exc.stage, code=exc.code,
                                          cpu_used=2 if smooth_color or grid else 4, smooth_color=smooth_color,
                                          sampling=sampling))
            path.unlink(missing_ok=True)
            break
        attempts.append(attempt)
        if rescue:
            reason = "bounded_rescue" if best is not None else f"bounded_rescue_{attempt.status}"
            break
        size = attempt.bytes
        if sampling == "444":
            if attempt.status == "over_budget" and not profile_retry and index + 1 < max_attempts:
                path.unlink()
                profile_retry = True
                # Large misses (for example saturated, wide areas) need a
                # more conservative second estimate than a marginal miss.
                slope = 26 if size > budget * 1.2 else 14
                crf = min(60, crf + max(2, ceil(slope * log2(size / budget))))
                continue
            reason = "profile_improved" if best.attempt is attempt else f"profile_{attempt.status}"
            break
        if attempt.status == "over_budget":
            path.unlink()
            over = attempt
            if fit is not None:
                next_crf = _between(over, fit, budget)
                if next_crf is not None:
                    crf = next_crf
                    continue
                reason = "refinement_over_budget"
                break
            higher = min(60, crf + max(1, ceil(11 * log2(size / budget))))
            if grid == 0 and has_alpha and not smooth_color and crf >= 48 and index >= max_attempts - 3:
                # At high quantization alpha often fails. Filter only the
                # color planes and try the slower preset at the same cadence.
                smooth_color, crf, over = True, max(18, higher - 5), None
            elif grid == 0 and len(plans) > 1 and (crf == 60 or (index == max_attempts - 2 and index > 0)):
                grid, crf, over, smooth_color = 1, higher, None, False
            elif crf < 60:
                crf = higher
            else:
                reason = "compression_limit"
                break
            continue

        if attempt.status == "invalid_alpha":
            path.unlink()
            if best is not None:
                reason = "refinement_alpha"
                break
            if grid == 0 and index + 1 < max_attempts:
                if not smooth_color:
                    smooth_color, crf, over = True, max(18, crf - 5), None
                    continue
                if len(plans) > 1:
                    grid, over, smooth_color = 1, None, False
                    continue
            raise ConversionError("invalid_output", "VP9 encoding did not preserve the decoded transparency.",
                                  {"attempts": [asdict(attempt) for attempt in attempts]},
                                  stage="output_validation")
        if attempt.quality.score <= 1.6:
            reason = "low_visible_error"
            break
        if (adaptive_color and grid == 0 and not smooth_color and index + 1 < max_attempts
                and crf <= 24 and stats.chroma_range >= 8 and attempt.quality.score >= 1.9):
            sampling = "444"
            crf = min(42, max(0, crf + 4 - ceil(12 * log2(budget / size))))
            continue
        fit = attempt
        next_crf = None
        if crf > 0 and size < budget * 0.97:
            if over is None:
                next_crf = max(0, crf - max(1, ceil(11 * log2(budget / size))))
            else:
                next_crf = _between(over, fit, budget)
        if next_crf is None:
            reason = "crf_floor" if crf == 0 else "budget_frontier"
            break
        crf = next_crf
    if best is None:
        raise ConversionError("budget_exhausted", "No verified VP9 candidate fits the requested byte budget.",
                              {"reason": reason, "attempts": [asdict(attempt) for attempt in attempts]},
                              stage="vp9_encode")
    return best, tuple(attempts), stats, reason

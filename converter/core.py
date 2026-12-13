"""Synchronous, local conversion of one image to a Telegram custom emoji."""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
from math import isfinite
from pathlib import Path
from tempfile import TemporaryDirectory
import sys
from time import monotonic
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from PIL import Image

from converter._process import Cancellation, ConversionError, Deadline, conversion_stage
from converter._render import FRAME_BYTES, SIDE

if TYPE_CHECKING:
    from converter._vp9 import Complexity, EncodeAttempt

VIDEO_EMOJI_MAX_BYTES = 64 * 1024
VIDEO_BUDGET = VIDEO_EMOJI_MAX_BYTES - 536


@dataclass(frozen=True)
class Options:
    static_format: Literal["webp", "png"] = "webp"
    video_budget: int = VIDEO_BUDGET
    max_attempts: int = 5
    timeout_seconds: float = 20
    max_input_bytes: int = 12 * 1024 * 1024
    max_pixels: int = 512 * 512
    max_side: int = 2048
    max_frames: int = 1000
    max_decode_pixels: int = 32_000_000
    max_source_duration_ms: int = 120_000
    max_frame_bytes: int = 8 * 1024 * 1024
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    color_sampling: Literal["420", "adaptive"] = "420"

    def __post_init__(self):
        defaults = {
            "video_budget": (1, VIDEO_BUDGET), "max_attempts": (1, 5),
            "max_input_bytes": (1, 12 * 1024 * 1024),
            "max_pixels": (1, 512 * 512), "max_side": (1, 2048),
            "max_frames": (1, 1000), "max_decode_pixels": (1, 32_000_000),
            "max_source_duration_ms": (1, 120_000), "max_frame_bytes": (FRAME_BYTES, 8 * 1024 * 1024),
        }
        for field, (low, high) in defaults.items():
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise ConversionError("invalid_options", f"{field} must be between {low} and {high}.")
        if self.static_format not in ("webp", "png"):
            raise ConversionError("invalid_options", "Static format must be webp or png.")
        if self.color_sampling not in ("420", "adaptive"):
            raise ConversionError("invalid_options", "Video color sampling must be 420 or adaptive.")
        if (type(self.timeout_seconds) not in (int, float) or not isfinite(self.timeout_seconds)
                or not 0 < self.timeout_seconds <= 120):
            raise ConversionError("invalid_options", "Timeout must be greater than zero and at most 120 seconds.")
        if not all(isinstance(tool, str) and tool.strip() for tool in (self.ffmpeg, self.ffprobe)):
            raise ConversionError("invalid_options", "Media executable names must be nonempty strings.")


@dataclass(frozen=True)
class Source:
    format: str
    width: int
    height: int
    frames: int
    duration_ms: int


@dataclass(frozen=True)
class ConversionResult:
    path: Path
    format: Literal["webp", "png", "webm"]
    width: int
    height: int
    bytes: int
    source: Source
    duration_ms: float
    fps: str | None
    frames: int
    has_alpha: bool
    window_ms: tuple[int, int] | None
    truncated: bool
    elapsed_ms: float
    stop_reason: str
    crf: int | None = None
    profile: str | None = None
    complexity: Complexity | None = None
    attempts: tuple[EncodeAttempt, ...] = ()
    validation: Literal["local"] = "local"


def _render(source: Path, scratch: Path, options: Options, deadline: Deadline) -> dict:
    report = scratch / "render.json"
    command = [sys.executable, "-m", "converter._render", str(source), str(scratch), json.dumps(asdict(options))]
    if deadline.run(command, cwd=Path(__file__).resolve().parents[1], stdout=report).returncode != 0:
        raise ConversionError("decode_failed", "The isolated image decoder did not complete.")
    try:
        if report.stat().st_size > 128 * 1024:
            raise ValueError
        data = json.loads(report.read_bytes())
    except (OSError, ValueError) as exc:
        raise ConversionError("decode_failed", "The image decoder returned invalid metadata.") from exc
    if data.get("error"):
        raise ConversionError(data["error"], data["message"])
    return data


def _check_static(path: Path, rendered: bytes, format_: str) -> bool:
    if not 0 < path.stat().st_size <= 512_000:
        raise ConversionError("invalid_output", "Static output exceeds its local size limit.")
    try:
        with Image.open(path, formats=(format_.upper(),)) as image:
            if (image.format != format_.upper() or image.size != (SIDE, SIDE)
                    or getattr(image, "n_frames", 1) != 1 or image.convert("RGBA").tobytes() != rendered):
                raise ConversionError("invalid_output", "Static output is not a lossless 100×100 image.")
    except (OSError, ValueError) as exc:
        raise ConversionError("invalid_output", "Static output could not be decoded.") from exc
    return any(value < 255 for value in rendered[3::4])


def convert(
    source: str | Path, work_dir: str | Path, options: Options | None = None,
    *, cancel: Cancellation | None = None,
) -> ConversionResult:
    """Convert one local file. The caller owns the returned file on success.

    Each call gets an isolated scratch directory. A future scheduler may acquire
    an external resource slot around this call and release it between emotes.
    """
    options = options if options is not None else Options()
    started = monotonic()
    deadline = Deadline(options.timeout_seconds, cancel)
    staged = None
    try:
        stage = "source_decode"
        deadline.check()
        source, work_dir = Path(source).absolute(), Path(work_dir).resolve()
        work_dir.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(prefix=".7tg-", dir=work_dir) as temporary:
            scratch = Path(temporary)
            info = _render(source, scratch, options, deadline)
            original = Source(**info["source"], duration_ms=info["duration_ms"])
            if original.frames == 1:
                stage = "output_validation"
                format_ = options.static_format
                candidate_path = scratch / f"static.{format_}"
                has_alpha = _check_static(candidate_path, (scratch / "static.rgba").read_bytes(), format_)
                details = dict(duration_ms=0, fps=None, frames=1, has_alpha=has_alpha, window_ms=None,
                               truncated=False, stop_reason="lossless_static")
            else:
                from converter._vp9 import choose, rgba

                format_ = "webm"
                input_path = scratch / "frames.rgba"
                if not 0 < input_path.stat().st_size <= options.max_frame_bytes:
                    raise ConversionError("decode_failed", "Invalid intermediate frame storage.")
                plans = info["grids"]
                start, end = info["window"]
                stage = "vp9_encode"
                selected, attempts, stats, reason = choose(
                    scratch, rgba(input_path.read_bytes()), plans, options.video_budget,
                    options.max_attempts, options.ffmpeg, options.ffprobe, end - start, deadline,
                    adaptive_color=options.color_sampling == "adaptive",
                )
                candidate_path = selected.path
                details = dict(duration_ms=selected.duration_ms, fps=selected.fps, frames=selected.frame_count,
                               has_alpha=selected.has_alpha, window_ms=(start, end),
                               truncated=(start != 0 or end != original.duration_ms), stop_reason=reason,
                               crf=selected.attempt.crf, profile=selected.attempt.profile,
                               complexity=stats, attempts=attempts)
            stage = "output_validation"
            size = candidate_path.stat().st_size
            if format_ == "webm" and not 0 < size <= options.video_budget:
                raise ConversionError("invalid_output", "Final WebM exceeds the requested byte limit.")
            stage = "publish_result"
            deadline.check()
            result_path = work_dir / f"emoji-{uuid4().hex}.{format_}"
            staged = result_path.with_suffix(".part")
            candidate_path.replace(staged)
        deadline.check()
        staged.replace(result_path)
        return ConversionResult(result_path, format_, SIDE, SIDE, size, original,
                                elapsed_ms=round((monotonic() - started) * 1000, 2), **details)
    except ConversionError as exc:
        if exc.stage is None:
            exc.stage = stage
        raise
    except OSError as exc:
        raise ConversionError("io_error", "Unable to access the source or working directory.", stage=stage) from exc
    finally:
        if staged is not None:
            with conversion_stage("publish_result"):
                staged.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("work_dir", type=Path)
    parser.add_argument("--static-format", choices=("webp", "png"), default="webp")
    parser.add_argument("--budget", type=int, default=VIDEO_BUDGET)
    parser.add_argument("--timeout", type=float, default=20)
    parser.add_argument("--color-sampling", choices=("420", "adaptive"), default="420")
    args = parser.parse_args()
    try:
        result = convert(args.source, args.work_dir, Options(
            static_format=args.static_format, video_budget=args.budget, timeout_seconds=args.timeout,
            color_sampling=args.color_sampling,
        ))
    except KeyboardInterrupt:
        return 130
    except ConversionError as exc:
        error = {"error": exc.code, "stage": exc.stage, "message": str(exc)}
        if exc.details:
            error["details"] = exc.details
        print(json.dumps(error), file=sys.stderr)
        return 1
    print(json.dumps(asdict(result), default=str, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())

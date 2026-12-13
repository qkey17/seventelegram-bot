"""One benchmark trial per process so the driver can sample resource use."""

from fractions import Fraction
import json
from math import gcd
from pathlib import Path
import sys
from time import perf_counter

from media import (
    MAX_DURATION, VIDEO_TARGET, encode_video, frame_grid, load_image, resized,
)

ROOT = Path(__file__).resolve().parents[1]


def main():
    source, output, mode = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
    started = perf_counter()
    result = {"parameters": {}, "trials": []}
    if mode == "legacy":
        sys.path.insert(0, str(ROOT))
        from converter.converter import convert_webp_to_webm

        ok, reason = convert_webp_to_webm(source, output, source_size=source.stat().st_size)
        result["error"] = None if ok and output.stat().st_size else (reason or "empty video")
    else:
        clip = load_image(source)
        method = mode if mode in {"nearest", "bilinear", "linear"} else "lanczos"
        clip = resized(clip, method)
        if len(clip.frames) == 1:
            if mode == "png":
                clip.frames[0].save(output, optimize=True)
            else:
                lossless = mode != "lossy85"
                clip.frames[0].save(output, lossless=lossless, quality=100 if lossless else 85, method=6)
            result["parameters"] = {"resize": method, "lossless": mode != "lossy85"}
        else:
            duration = min(clip.duration, MAX_DURATION)
            rate_limits = [30, 24, 20, 15] if mode.startswith("adaptive") else [30]
            if mode == "adaptive_native":
                step = gcd(*clip.durations)
                rate_limits = [min(Fraction(30), Fraction(1000, step))]
            crfs = [18, 26, 34, 42, 52] if mode.startswith("adaptive") else [32]
            size_target = (64 * 1024) if mode == "adaptive64" else VIDEO_TARGET
            best = None
            temporary = output.with_suffix(".candidate.webm")
            try:
                for fps in rate_limits:
                    times, rate = frame_grid(duration, fps)
                    data = b"".join(frame.tobytes() for frame in clip.at(times))
                    for crf in crfs:
                        params = {"resize": method, "fps_target": float(fps), "fps": str(rate), "crf": crf}
                        encode_video(data, rate, temporary, crf)
                        byte_count = temporary.stat().st_size
                        result["trials"].append({**params, "bytes": byte_count})
                        if byte_count <= size_target or not mode.startswith("adaptive"):
                            temporary.replace(output)
                            best = params
                            break
                    if best:
                        break
            finally:
                temporary.unlink(missing_ok=True)
            result["parameters"] = best
            if best is None:
                result["error"] = "No candidate met the target budget"
    result["work_ms"] = round((perf_counter() - started) * 1000, 1)
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()

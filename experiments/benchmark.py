"""Run the untouched converter and independent candidates on the same sample."""

import argparse
import csv
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
from time import perf_counter

import psutil

from media import MAX_DURATION, VIDEO_LIMIT, full_duration, load_image, metrics, probe_video, resized, run

WORKER = Path(__file__).with_name("worker.py")


def trial(source, output, mode, *, worker=WORKER):
    started = perf_counter()
    peak_rss = 0
    peak_disk = 0
    timed_out = False
    with tempfile.TemporaryDirectory() as scratch:
        scratch_path = Path(scratch)
        isolated_source = scratch_path / source.name
        if mode == "legacy":
            # The legacy entry point creates its frame directories beside the input.
            isolated_source.write_bytes(source.read_bytes())
        else:
            isolated_source = source
        local_output = scratch_path / output.name
        with tempfile.TemporaryFile() as log:
            with psutil.Popen([sys.executable, str(worker), str(isolated_source), str(local_output), mode],
                              stdout=log, stderr=subprocess.DEVNULL, env={**os.environ, "PYTHONUTF8": "1"}) as child:
                while child.poll() is None:
                    rss = 0
                    try:
                        processes = [child, *child.children(recursive=True)]
                    except psutil.NoSuchProcess:
                        processes = []
                    for process in processes:
                        try:
                            rss += process.memory_info().rss
                        except (psutil.NoSuchProcess, psutil.AccessDenied):
                            continue
                    peak_rss = max(peak_rss, rss)
                    disk = 0
                    for file in scratch_path.rglob("*"):
                        try:
                            if file.is_file() and file != isolated_source:
                                disk += file.stat().st_size
                        except FileNotFoundError:
                            continue
                    peak_disk = max(peak_disk, disk)
                    if perf_counter() - started >= 180:
                        timed_out = True
                        for process in reversed(processes):
                            try:
                                process.kill()
                            except psutil.NoSuchProcess:
                                continue
                        child.wait(timeout=5)
                        break
                    try:
                        child.wait(timeout=0.025)
                    except psutil.TimeoutExpired:
                        pass
            log.seek(0)
            text = log.read().decode("utf-8")
        wall_ms = round((perf_counter() - started) * 1000, 1)
        if child.returncode == 0:
            details = json.loads(text)
        else:
            details = {"error": "Worker exceeded 180 seconds" if timed_out else f"Worker exit {child.returncode}"}
        if not details.get("error") and local_output.exists() and local_output.stat().st_size:
            peak_disk = max(peak_disk, local_output.stat().st_size)
            output.write_bytes(local_output.read_bytes())
        return {**details, "wall_ms": wall_ms, "peak_tree_rss_mib": round(peak_rss / 2**20, 2),
                "peak_fs_bytes": peak_disk}


def save_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row if key not in {"trials", "parameters"}))
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def video_matches(result, expects_alpha):
    return (
        result["codec"] == "vp9" and "webm" in result["container"] and result["width"] == result["height"] == 100
        and result["streams"] == 1 and 0 < result["duration_ms"] <= 3000
        and 0 < result["fps"] <= 30 and result["bytes"] <= VIDEO_LIMIT
        and (not expects_alpha or (result["alpha_flag"] and result["alpha_min"] < 255))
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("experiments/artifacts"))
    parser.add_argument("--sample", action="append", help="Run only named samples, with a separate --output copy")
    args = parser.parse_args()
    root = args.output.resolve()
    manifest = json.loads((root / "samples-manifest.json").read_text(encoding="utf-8"))
    converted = root / "converted"
    converted.mkdir(exist_ok=True)
    rows, inputs, references = [], [], []
    for item in manifest["samples"]:
        key = item["key"]
        if args.sample and key not in args.sample:
            continue
        downloaded = item["downloaded"]
        legacy = root / downloaded[item["legacy"]]["file"]
        ref_variant = "4x.webp" if item["animated"] else "4x.png"
        ref_source = root / downloaded[ref_variant]["file"]
        ref_clip = resized(load_image(ref_source), "linear")
        src_duration, src_frames, shape = full_duration(ref_source)
        horizon = min(MAX_DURATION, src_duration)
        has_alpha = any(frame.getchannel("A").getextrema()[0] < 255 for frame in ref_clip.frames)
        references.append({"sample": key, "source": ref_variant, "width": shape[0], "height": shape[1],
                           "frames": src_frames, "duration_ms": src_duration,
                           "target_duration_ms": horizon, "expects_alpha": has_alpha,
                           "observed_ms_first_seconds": sorted(set(ref_clip.durations))})
        for variant, data in downloaded.items():
            source = root / data["file"]
            started = perf_counter()
            frames = resized(load_image(source), "linear")
            decode_fit_ms = round((perf_counter() - started) * 1000, 1)
            duration, count, size = full_duration(source)
            inputs.append({"sample": key, "variant": variant, "bytes": data["bytes"], "frames": count,
                           "width": size[0], "height": size[1], "duration_ms": duration,
                           "decode_fit_ms": decode_fit_ms,
                           **metrics(ref_clip, frames, horizon, item["animated"])})

        if item["animated"]:
            configs = [("legacy", legacy, "webm"), ("fixed32", legacy, "webm"),
                       ("adaptive64", legacy, "webm"), ("adaptive", legacy, "webm")]
        else:
            configs = [("legacy", legacy, "webm"), ("png", ref_source, "png"),
                       ("lanczos", ref_source, "webp"), ("bilinear", ref_source, "webp"),
                       ("nearest", ref_source, "webp"), ("linear", ref_source, "webp"),
                       ("lossy85", ref_source, "webp"), ("webp_input", legacy, "webp")]

        for mode, source, extension in configs:
            output = converted / f"{key}-{mode}.{extension}"
            output.unlink(missing_ok=True)
            result = {"sample": key, "mode": mode, "source": source.name, **trial(source, output, mode)}
            if output.is_file():
                result.update(bytes=output.stat().st_size, file=output.relative_to(root).as_posix())
                try:
                    if extension == "webm":
                        candidate, probed = probe_video(output)
                    else:
                        candidate = load_image(output)
                        width, height = candidate.frames[0].size
                        probed = {"width": width, "height": height, "duration_ms": 0, "frames": len(candidate.frames)}
                    result.update(probed)
                    result.update(metrics(ref_clip, candidate, horizon, item["animated"]))
                    result["local_constraints"] = (
                        video_matches(result, has_alpha) if extension == "webm" else
                        result["width"] == result["height"] == 100 and result["frames"] == 1
                        and result["bytes"] <= 512 * 1024 and (not has_alpha or result["alpha_min"] < 255)
                    )
                    if item["animated"]:
                        result["error_duration_ms"] = round(result["duration_ms"] - horizon, 3)
                except (ValueError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
                    result.update(error=f"Validation failed: {type(exc).__name__}", local_constraints=False)
            rows.append(result)
            print(key, mode, result.get("bytes", "-"), result.get("local_constraints", "-"),
                  result.get("error", ""), flush=True)
            save_csv(root / "results.csv", rows)
    versions = {
        "platform": platform.platform(), "python": platform.python_version(),
        "packages": {name: version(name) for name in ("Pillow", "numpy", "psutil", "requests", "python-telegram-bot")},
        "cpu_logical": os.cpu_count(), "cpu_model": os.environ.get("PROCESSOR_IDENTIFIER", platform.processor()),
        "ram_gib": round(psutil.virtual_memory().total / 2**30, 2),
        "ffmpeg": run("ffmpeg", "-version").decode().splitlines()[0],
        "ffprobe": run("ffprobe", "-version").decode().splitlines()[0],
        "webpmux": run("webpmux", "-version").decode().strip(),
        "imagemagick": run("magick", "-version").decode().splitlines()[0],
    }
    bundle = {"environment": versions, "references": references, "source_variants": inputs, "outputs": rows}
    (root / "results.json").write_text(json.dumps(bundle, ensure_ascii=False, indent=2), encoding="utf-8")
    save_csv(root / "source-variants.csv", inputs)


if __name__ == "__main__":
    main()

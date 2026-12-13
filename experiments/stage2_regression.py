"""Rerun the Stage 1 baseline and prototype alongside the public Stage 2 core."""

import argparse
from hashlib import sha256
from html import escape
from importlib.metadata import version
import json
from pathlib import Path
import platform
from statistics import median

from benchmark import save_csv, trial, video_matches
from gallery import motion, panel
from media import load_image, metrics, probe_video, resized, run


def generate_gallery(root, rendered):
    target = root / "gallery"
    target.mkdir(exist_ok=True)
    sections = []
    for key, name, horizon, columns in rendered:
        stills = f"{key}-stills.png"
        panel(target / stills, name, columns,
              [horizon * fraction for fraction in (0.04, 0.18, 0.37, 0.56, 0.75, 0.94)] if horizon else [0])
        previews = ""
        if horizon:
            for label, gray in (("dark", "#181818"), ("light", "#f4f4f4")):
                filename = f"{key}-{label}.png"
                motion(target / filename, columns, horizon, gray)
                previews += f'<img loading="lazy" src="{filename}" alt="{label} background">'
        sections.append(f'<section><h2>{escape(name)}</h2><details><summary>Синхронные кадры</summary>'
                        f'<img loading="lazy" src="{stills}" alt="Сравнение кадров"></details>'
                        f'<details><summary>Анимированное сравнение</summary>{previews}</details></section>'
                        if horizon else f'<section><h2>{escape(name)}</h2><img loading="lazy" src="{stills}"'
                        ' alt="Сравнение статики"></section>')
    page = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>7TG — сравнение этапа 2</title><style>
body{margin:32px auto;padding:0 24px;max-width:1024px;font:16px/1.5 system-ui;color:#171b35;background:#edf0f8}
img{max-width:100%;height:auto;vertical-align:top}details{margin:.6rem 0}summary{cursor:pointer}
section{border-top:1px solid #bcc4d8;padding:12px 0}h2{margin:.25rem 0}
</style><h1>7TG — сравнение этапа 2</h1>
<p>7TV fit — исходник после пропорционального вписывания. Baseline — штатный алгоритм.
Prototype — эксперимент первого этапа. Core — автономное ядро второго этапа.</p>
<p>Кадры сравниваются в одинаковые моменты времени. В превью используется окно исходника до 3 секунд.</p>
"""
    (target / "index.html").write_text(page + "\n".join(sections) + "</html>", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage1", type=Path, default=Path("experiments/artifacts"))
    parser.add_argument("--output", type=Path, default=Path("experiments/stage2-artifacts"))
    parser.add_argument("--no-gallery", action="store_true")
    parser.add_argument("--sample", action="append")
    args = parser.parse_args()
    stage1, root = args.stage1.resolve(), args.output.resolve()
    converted = root / "converted"
    converted.mkdir(parents=True, exist_ok=True)
    samples = json.loads((stage1 / "samples-manifest.json").read_text(encoding="utf-8"))["samples"]
    stats = json.loads((stage1 / "results.json").read_text(encoding="utf-8"))["references"]
    references = {item["sample"]: item for item in stats}
    rows, rendered = [], []
    for item in samples:
        key = item["key"]
        if args.sample and key not in args.sample:
            continue
        ref = references[key]
        used = item["downloaded"]
        meta = used[ref["source"]]
        reference_path = stage1 / meta["file"]
        legacy_path = stage1 / used[item["legacy"]]["file"]
        for input_path, digest in ((reference_path, meta["sha256"]), (legacy_path, used[item["legacy"]]["sha256"])):
            if sha256(input_path.read_bytes()).hexdigest() != digest:
                raise ValueError(f"Source hash differs from Stage 1: {key}")
        reference = resized(load_image(reference_path), "linear")
        horizon = ref["target_duration_ms"]
        columns = [("7TV fit", meta, reference)]
        for name, mode, source in (
            ("legacy", "legacy", legacy_path),
            ("prototype", "adaptive" if horizon else "linear", legacy_path if horizon else reference_path),
            ("core", "core", reference_path),
        ):
            extension = "webm" if name == "legacy" or horizon else "webp"
            output = converted / f"{key}-{name}.{extension}"
            output.unlink(missing_ok=True)
            kwargs = {"worker": Path(__file__).with_name("stage2_worker.py")} if name == "core" else {}
            result = {"sample": key, "kind": "video" if horizon else "static", "mode": name,
                      "source": source.name, **trial(source, output, mode, **kwargs)}
            if output.is_file():
                result.update(file=output.relative_to(root).as_posix(), bytes=output.stat().st_size,
                              sha256=sha256(output.read_bytes()).hexdigest())
                if extension == "webm":
                    clip, info = probe_video(output)
                    result.update(info, **metrics(reference, clip, horizon, bool(horizon)))
                    result["video_constraints"] = video_matches(result, ref["expects_alpha"])
                    result["duration_error_ms"] = round(result["duration_ms"] - horizon, 3) if horizon else None
                else:
                    clip = load_image(output)
                    result.update(metrics(reference, clip, 0, False))
                result["expected_format"] = (extension == "webm") == bool(horizon)
                columns.append(({"legacy": "Baseline", "prototype": "Prototype", "core": "Core"}[name], result, clip))
            rows.append(result)
            print(key, name, result.get("bytes", result.get("error", "-")), result["wall_ms"], flush=True)
            save_csv(root / "regression.csv", [{k: v for k, v in r.items() if k != "conversion"} for r in rows])
        rendered.append((key, item["name"], horizon, columns))
    summary = {}
    for kind in ("video", "static"):
        for mode in ("legacy", "prototype", "core"):
            subset = [r for r in rows if r["kind"] == kind and r["mode"] == mode and "file" in r]
            if subset:
                summary[f"{kind}_{mode}"] = {
                    **{field: round(median(r[field] for r in subset), 3) for field in
                       ("mae_dark", "mae_light", "mae_alpha", "alpha_iou", "wall_ms", "bytes", "peak_tree_rss_mib")},
                    "max_rss_mib": max(r["peak_tree_rss_mib"] for r in subset),
                    "max_scratch_bytes": max(r["peak_fs_bytes"] for r in subset),
                    "outputs": len(subset),
                }
    environment = {"platform": platform.platform(), "python": platform.python_version(),
                   "versions": {p: version(p) for p in ("Pillow", "numpy", "psutil")},
                   "ffmpeg": run("ffmpeg", "-version").decode().splitlines()[0],
                   "ffprobe": run("ffprobe", "-version").decode().splitlines()[0]}
    (root / "regression.json").write_text(
        json.dumps({"environment": environment, "summary": summary, "outputs": rows}, indent=2), encoding="utf-8"
    )
    if not args.no_gallery:
        generate_gallery(root, rendered)
    if any("file" not in row or (row["mode"] == "core" and row["kind"] == "video"
                                 and not row.get("video_constraints")) for row in rows):
        raise SystemExit("At least one expected output is missing or invalid.")


if __name__ == "__main__":
    main()

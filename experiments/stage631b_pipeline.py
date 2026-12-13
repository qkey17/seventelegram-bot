"""Compare both adaptive algorithms at the same budget in separate processes."""

import argparse
from dataclasses import asdict
from hashlib import sha256
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import subprocess
import sys

from benchmark import trial

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = ("shto", "beercat", "catclap", "dance")
MODES = ("a45013a", "stage631b", "stage631c-420", "stage631c-adaptive")


def panels(args):
    from fractions import Fraction
    from stage631a_quality import Fit, open_source, panel, source_delays, select_window, vp9
    from converter._process import Deadline
    from PIL import Image

    document = json.loads((args.output / "pipeline.json").read_bytes())
    for name in dict.fromkeys(row["sample"] for row in document["pipeline"]):
        sources = []
        for mode in dict.fromkeys(row["version"] for row in document["pipeline"]):
            record = next(r for r in document["pipeline"] if r["sample"] == name and r["version"] == mode)
            result = record.get("conversion")
            if result:
                video = args.output / f"{name}-{mode}.webm"
                sources.append((f"{mode} | {result['bytes']} bytes",
                                vp9.decode(video, result["frames"], "ffmpeg", Deadline(30, None))))
        if name == "dance" and args.legacy is not None:
            video = args.legacy
            sources.insert(0, ("Old | 246649 bytes", vp9.decode(video, 90, "ffmpeg", Deadline(30, None))))
        media = (args.sources / f"{name}-4x.webp").read_bytes()
        with open_source(media) as image:
            stops = source_delays(media, image, 0, image.n_frames, 120_000)
            fit = Fit(image)
            span = select_window(sum(stops)).duration_ms
            for fraction in (Fraction(1, 5), Fraction(3, 5)):
                passed = 0
                for index, delay in enumerate(stops):
                    passed += delay
                    if passed > span * fraction:
                        break
                image.seek(index)
                columns = [("Prepared 100x100", fit(image)),
                           *[(label, Image.fromarray(clip[int(len(clip)*fraction)])) for label, clip in sources]]
                for scale in (1, 2):
                    panel(columns, scale).save(args.output / f"{name}-{int(fraction*100)}pct-{scale}x.png")


def worker(source, output, mode):
    root = os.environ["TG7_COMPARISON_BASELINE"] if mode == "a45013a" else str(ROOT)
    sys.path.insert(0, root)
    from converter.core import ConversionError, Options, convert

    try:
        options = Options(video_budget=65_000, color_sampling="adaptive") if mode == "stage631c-adaptive" else Options(
            video_budget=65_000,
        )
        result = convert(source, output.parent, options)
        result.path.replace(output)
        metadata = asdict(result)
        metadata.pop("path")
        print(json.dumps({"conversion": metadata, "output_digest": sha256(output.read_bytes()).hexdigest()}))
    except ConversionError as exc:
        print(json.dumps(dict(error=exc.code, details=exc.details)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("baseline", type=Path, help="Extracted a45013a converter/")
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--panels-only", action="store_true")
    parser.add_argument("--legacy", type=Path)
    parser.add_argument("--adaptive-comparison", action="store_true")
    parser.add_argument("--sample", choices=(*SAMPLES, "partypls"))
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    if args.panels_only:
        panels(args)
        return
    os.environ["TG7_COMPARISON_BASELINE"] = str(args.baseline.resolve())
    rows = []
    samples = (*SAMPLES, "partypls") if args.adaptive_comparison else SAMPLES
    if args.sample:
        samples = (args.sample,)
    modes = MODES[2:] if args.adaptive_comparison else MODES[:2]
    for name in samples:
        for repeat in range(1, args.repeat + 1):
            for mode in modes:
                target = args.output / f"{name}-{mode}.webm"
                target.unlink(missing_ok=True)
                row = trial((args.sources / f"{name}-4x.webp").resolve(), target, mode,
                            worker=Path(__file__).resolve())
                rows.append(dict(sample=name, repeat=repeat, version=mode, **row))
                print(name, mode, row["wall_ms"], row.get("error") or row["conversion"]["bytes"], flush=True)
    environment = dict(os=platform.system(), python=platform.python_version(),
                       **{key: version(key) for key in ("Pillow", "numpy", "psutil")},
                       **{tool: subprocess.check_output([tool, "-version"], timeout=10).decode().splitlines()[0]
                          for tool in ("ffmpeg", "ffprobe")})
    (args.output / "pipeline.json").write_text(json.dumps(dict(environment=environment, pipeline=rows), indent=2),
                                               encoding="utf-8")


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[-1] in MODES:
        worker(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
    else:
        main()

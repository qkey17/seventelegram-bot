"""Measure the old and new conversion trees on the same inputs and tools."""

import argparse
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import platform
import subprocess

from benchmark import trial
from stage631a_quality import SAMPLES


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("baseline", type=Path, help="Checkout of 867640e with experiments/stage2_worker.py")
    parser.add_argument("output", type=Path)
    parser.add_argument("--repeat", type=int, default=2)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    current_worker = Path(__file__).with_name("stage2_worker.py")
    old_worker = args.baseline.resolve() / "experiments" / current_worker.name
    rows = []
    for name in (*SAMPLES, "paidchatter"):
        source = (args.sources / f"{name}-4x.webp").resolve()
        suffix = ".webp" if name == "paidchatter" else ".webm"
        for run in range(1, args.repeat + 1):
            for label, worker in (("867640e", old_worker), ("stage631a", current_worker)):
                output = args.output / f"{name}-{label}{suffix}"
                output.unlink(missing_ok=True)
                row = trial(source, output, "core", worker=worker)
                if not output.exists():
                    raise RuntimeError(f"{name} {label}: {row}")
                rows.append(dict(name=name, version=label, repeat=run,
                                 sha256=sha256(output.read_bytes()).hexdigest(), **row))
                print(name, label, run, row["wall_ms"], row["conversion"]["bytes"], flush=True)
    environment = {"os": platform.system(), "python": platform.python_version(),
                   **{key: version(key) for key in ("Pillow", "numpy", "psutil")}}
    for command in ("ffmpeg", "ffprobe"):
        environment[command] = subprocess.check_output([command, "-version"], timeout=10).decode().splitlines()[0]
    (args.output / "pipeline.json").write_text(
        json.dumps(dict(environment=environment, pipeline=rows), indent=2) + "\n", encoding="utf-8",
    )


if __name__ == "__main__":
    main()

"""Compare native cadence, AVIF inputs and ZIP methods with the main run."""

import argparse
from io import BytesIO
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from benchmark import save_csv, trial, video_matches
from media import load_image, metrics, probe_video, resized


def zip_size(files, compression):
    stream = BytesIO()
    with ZipFile(stream, "w", compression) as archive:
        for path in files:
            archive.writestr(path.name, path.read_bytes())
    return len(stream.getvalue())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("experiments/artifacts"))
    root = parser.parse_args().output.resolve()
    samples = json.loads((root / "samples-manifest.json").read_text(encoding="utf-8"))["samples"]
    results = json.loads((root / "results.json").read_text(encoding="utf-8"))
    sample_by_key = {sample["key"]: sample for sample in samples}
    ref_by_key = {row["sample"]: row for row in results["references"]}
    comparisons = {
        "adaptive_native": ("4x.webp", "adaptive_native", ("shto", "arrive", "beercat")),
        "adaptive_avif": ("4x.avif", "adaptive", ("shto", "dance", "beercat")),
    }
    rows = []
    for name, (variant, mode, keys) in comparisons.items():
        for key in keys:
            ref = ref_by_key[key]
            source_meta = sample_by_key[key]["downloaded"]
            horizon = ref["target_duration_ms"]
            reference = resized(load_image(root / source_meta[ref["source"]]["file"]), "linear")
            source = root / source_meta[variant]["file"]
            path = root / "converted" / f"{key}-{name}.webm"
            path.unlink(missing_ok=True)
            row = {"sample": key, "mode": name, "source": source.name, **trial(source, path, mode)}
            if not row.get("error") and path.is_file():
                candidate, info = probe_video(path)
                row.update(info)
                row.update(metrics(reference, candidate, horizon))
                row.update(file=path.relative_to(root).as_posix(), bytes=path.stat().st_size)
                row["local_constraints"] = video_matches(row, ref["expects_alpha"])
                row["error_duration_ms"] = round(row["duration_ms"] - horizon, 3)
            rows.append(row)
            print(key, name, row.get("bytes"), row.get("local_constraints"), flush=True)
    files = [root / row["file"] for row in results["outputs"] if row["mode"] in ("adaptive", "linear")]
    archive = {"files": len(files), "stored": zip_size(files, ZIP_STORED), "deflated": zip_size(files, ZIP_DEFLATED)}
    (root / "profile-comparisons.json").write_text(
        json.dumps({"outputs": rows, "zip_bytes": archive}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    save_csv(root / "profile-comparisons.csv", rows)


if __name__ == "__main__":
    main()

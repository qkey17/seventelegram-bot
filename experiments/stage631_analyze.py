"""Summarize a large-MP4 trial and its post-completion window."""

import argparse
import json
from pathlib import Path

from stage62_analyze import summarize


def analyze(rows, minimum=800_000_000):
    samples = [row for row in rows if "elapsed" in row]
    large = [row for row in samples if row["local_mp4_bytes"] >= minimum]
    report = {"all_samples": summarize(rows), "minimum_large_file_bytes": minimum}
    if not large:
        report["large_mp4"] = None
        return report

    masked = []
    for row in rows:
        if "elapsed" in row and row["local_mp4_bytes"] < minimum:
            row = row | {"local_mp4_bytes": 0, "local_mp4_read_progress": False}
        masked.append(row)
    matching = summarize(masked)
    last = large[-1]
    after_normal_close = []
    for seconds in (10, 30, 60):
        later = next((row for row in samples if row["elapsed"] >= last["elapsed"] + seconds), None)
        if later:
            interval = [row for row in samples if last["elapsed"] < row["elapsed"] <= later["elapsed"]]
            left = last["groups"]["local_api"]
            right = later["groups"]["local_api"]
            after_normal_close.append({
                "seconds_after_last_large_descriptor": seconds,
                "actual_elapsed_seconds": round(later["elapsed"] - last["elapsed"], 3),
                "large_descriptor_still_visible": later["local_mp4_bytes"] >= minimum,
                "local_api_memory_before": left["current"], "local_api_memory_after": right["current"],
                "local_api_cpu_seconds": round((right["cpu_us"] - left["cpu_us"]) / 1_000_000, 4),
                "external_acknowledged_bytes": sum((row.get("local_tcp") or {}).get("acked", 0) for row in interval),
            })
    report["large_mp4"] = {
        "max_bytes": max(row["local_mp4_bytes"] for row in large),
        "windows": matching["mp4_observation_windows"],
        "read_overlap_seconds": matching["confirmed_overlap_seconds_sampled"],
        "tcp_overlap_seconds": matching["external_tcp_overlap_seconds_sampled"],
        "tcp_overlap_acknowledged_bytes": matching["external_tcp_overlap_acknowledged_bytes"],
        "post_normal_close": after_normal_close,
    }
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    parser.add_argument("--minimum-bytes", type=int, default=800_000_000)
    args = parser.parse_args()
    rows = [json.loads(line) for line in args.observations.read_text().splitlines()]
    print(json.dumps(analyze(rows, args.minimum_bytes), indent=2))

"""Summarize the anonymized stage 6.2 observations."""

import argparse
from bisect import bisect_left, bisect_right
import json
from pathlib import Path


def summarize(rows):
    samples = [row for row in rows if "elapsed" in row]
    if not samples:
        raise ValueError("No complete observations")
    first, last = samples[0], samples[-1]
    seconds = 0.0
    network_seconds = 0.0
    network_bytes = 0
    after_read = [row for row in samples if row["local_mp4_read_progress"]]
    for previous, sample in zip(samples, samples[1:]):
        # fd progress is measured over this interval. Require an attributable
        # media process under the same shared lease at both ends.
        if sample["local_mp4_read_progress"] and all(
                row["7tg_media"] and row["lock_owner"] == "7tg" for row in (previous, sample)):
            seconds += min(sample["elapsed"] - previous["elapsed"], 0.5)
    timeline = [row["elapsed"] for row in samples]
    for sample in samples:
        network = sample.get("local_tcp")
        if not network or network["from"] is None or network["acked"] < 64 * 1024:
            continue
        start, end = network["from"], sample["elapsed"]
        observations = samples[bisect_left(timeline, start - 0.02):bisect_right(timeline, end)]
        if (0 < end - start <= 1.5 and len(observations) >= 2 and
                all(row["local_mp4_bytes"] >= 20 * 1024**2 and row["7tg_media"] and row["lock_owner"] == "7tg"
                    for row in observations)):
            network_seconds += end - start
            network_bytes += network["acked"]
    groups = {}
    for name, initial in first["groups"].items():
        ending = last["groups"][name]
        groups[name] = {
            "observed_current_max": max(row["groups"][name]["current"] for row in samples),
            "kernel_peak_read_at_end": ending["peak"],
            "cpu_seconds": (ending["cpu_us"] - initial["cpu_us"]) / 1_000_000,
            "event_deltas": {key: value - initial["events"][key] for key, value in ending["events"].items()},
        }
    transfers = []
    rows_with_file = []
    for row in samples:
        if not row["local_mp4_bytes"]:
            continue
        if rows_with_file and row["elapsed"] - rows_with_file[-1][-1]["elapsed"] <= 1:
            rows_with_file[-1].append(row)
        else:
            rows_with_file.append([row])
    for rows in rows_with_file:
        transfers.append({
            "first": rows[0]["elapsed"], "last": rows[-1]["elapsed"],
            "bytes": max(row["local_mp4_bytes"] for row in rows),
            "min_ram_bytes": min(row["ram_available"] for row in rows),
            "progress_samples": sum(row["local_mp4_read_progress"] for row in rows),
            "concurrent_media_samples": sum(row["7tg_media"] for row in rows),
            "max_current_by_group": {name: max(row["groups"][name]["current"] for row in rows)
                                     for name in groups},
        })
    return {
        "samples": len(samples),
        "observation_seconds": last["elapsed"] - first["elapsed"],
        "min_ram_bytes": min(row["ram_available"] for row in samples),
        "min_disk_available_bytes": min(row["disk_available"] for row in samples),
        "max_7tg_spool_bytes": max(row["7tg_spool_bytes"] for row in samples),
        "mp4_observed_max_bytes": max(row["local_mp4_bytes"] for row in samples),
        "mp4_samples_with_read_progress": len(after_read),
        "mp4_observation_windows": transfers,
        "confirmed_overlap_seconds_sampled": round(seconds, 3),
        "external_tcp_overlap_seconds_sampled": round(network_seconds, 3),
        "external_tcp_overlap_acknowledged_bytes": network_bytes,
        "7tg_media_samples": sum(row["7tg_media"] for row in samples),
        "7tg_media_samples_with_7tg_slot": sum(
            row["7tg_media"] and row["lock_owner"] == "7tg" for row in samples),
        "7tg_media_samples_with_tcd_slot": sum(
            row["7tg_media"] and row["lock_owner"] == "tcd" for row in samples),
        "tcd_slot_samples": sum(row["lock_owner"] == "tcd" for row in samples),
        "memory_pressure_final": last["memory_pressure"],
        "groups": groups,
        "guard": [row["guard"] for row in rows if "guard" in row],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=Path)
    path = parser.parse_args().observations
    print(json.dumps(summarize([json.loads(line) for line in path.read_text().splitlines()]), indent=2))

"""Measure low-budget VP9 and generate four controlled SHTO import probes."""

import argparse
from bisect import bisect_right
from dataclasses import asdict
from hashlib import sha256
import json
from pathlib import Path
from fractions import Fraction
from itertools import accumulate
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

import numpy as np
from PIL import Image

from stage631a_quality import Fit, Trial, grids, open_source, select_window, source_delays, vp9
from converter._process import Deadline
from converter._timing import Grid

SAMPLES = ("shto", "beercat", "catclap", "dance")
BUDGET = 65_000


def vint(blob, position):
    bits = blob[position].bit_length()
    if not bits:
        raise ValueError("Invalid EBML VINT")
    width = 9 - bits
    marker = 1 << (7 * width)
    return width, int.from_bytes(blob[position:position + width], "big") ^ marker


def pad_segment(blob, target):
    # Generated FFmpeg files contain one finite segment immediately after the EBML header.
    if blob[:4] != bytes.fromhex("1a45dfa3"):
        raise ValueError("Missing EBML header")
    width, size = vint(blob, 4)
    segment = 4 + width + size
    if blob[segment:segment + 4] != bytes.fromhex("18538067"):
        raise ValueError("Missing WebM segment")
    start = segment + 4
    width, size = vint(blob, start)
    content = start + width
    if content + size != len(blob):
        raise ValueError("Need one finite WebM segment")
    extra = target - len(blob)
    # Four-byte EBML size leaves identical header structure for both controls.
    if not 5 <= extra < 2**28 or not size + extra < (1 << (7 * width)) - 1:
        raise ValueError("Invalid target WebM size")
    segment_size = ((1 << (7 * width)) | (size + extra)).to_bytes(width, "big")
    void = b"\xec" + ((1 << 28) | (extra - 5)).to_bytes(4, "big") + bytes(extra - 5)
    return blob[:start] + segment_size + blob[content:] + void


class Mode(Trial):
    def __init__(self, mode, pixel_format=None):
        super().__init__(2 if mode.startswith("slow") else 4, False, pixel_format=pixel_format)
        self.mode = mode

    def run(self, command, **kwargs):
        if self.mode == "altref" and "-auto-alt-ref" in command:
            command[command.index("-auto-alt-ref") + 1] = "1"
        if self.mode.startswith("aq") and "-cpu-used" in command:
            command[-1:-1] = ["-aq-mode", self.mode[-1]]
        if self.mode == "screen" and "-cpu-used" in command:
            command[-1:-1] = ["-tune-content", "screen"]
        if "blur" in self.mode and "-cpu-used" in command:
            index = command.index("-vf") + 1
            command[index] += f",gblur=sigma={self.mode.rsplit('-', 1)[1]}:planes=7"
        return super().run(command, **kwargs)


def trial(args, path, source, ref, primary, rate, span, crf, mode, pixel_format=None):
    timer = Mode(mode, pixel_format)
    alpha = bool((ref[..., 3] < 255).any())
    start = monotonic()
    try:
        size = vp9.encode(path, source, rate, crf, alpha, args.ffmpeg, timer)
        seconds = round(monotonic() - start, 3)
        duration, fps = vp9.probe(path, rate, len(ref), alpha, span, args.ffprobe, timer,
                                  **({"expected_profile": "Profile 1"} if pixel_format else {}))
        pixels = vp9.decode(path, len(ref), args.ffmpeg, timer)
        aligned = pixels[(np.arange(len(primary)) * 2 + 1) * len(pixels) // (2 * len(primary))]
        quality = vp9.quality(primary, aligned, timer)
        return dict(bytes=size, fps=fps, duration_ms=duration, encode_seconds=seconds,
                    total_seconds=round(monotonic() - start, 3), alpha_ok=vp9.alpha_matches(ref, pixels, timer),
                    score=quality.score, **asdict(quality))
    except vp9.ConversionError as exc:
        return {"error": exc.code}


def run(args, name, cadence=0):
    public = (args.sources / f"{name}-4x.webp").read_bytes()
    with open_source(public) as image:
        delays = source_delays(public, image, 0, image.n_frames, 120_000)
        window = select_window(sum(delays))
        plans = grids(delays, window)
        rate = plans[min(cadence, len(plans) - 1)]
        if cadence == 2:
            count = plans[0].count // 2
            span = window.end_ms - window.start_ms
            ends = list(accumulate(delays))
            rate = Grid(count, Fraction(count * 1000, span),
                        tuple(bisect_right(ends, (2 * i + 1) * span / (2 * count)) for i in range(count)))
        fit = Fit(image)
        frames = {}
        for index in sorted(set(rate.indices) | set(plans[0].indices)):
            image.seek(index)
            frames[index] = np.asarray(fit(image))
    ref = np.stack([frames[i] for i in rate.indices])
    primary = np.stack([frames[i] for i in plans[0].indices])
    span = window.end_ms - window.start_ms
    rows = []
    best = {}
    with TemporaryDirectory() as work:
        work = Path(work)
        source = work / "prepared.rgba"
        ref.tofile(source)
        crfs = (9, 10, 11, 12, 16, 20, 24, 28, 32, 36, 40, 44, 48, 52, 56, 60)
        configurations = [("default", None, crfs), ("slow", None, crfs), ("altref", None, crfs)]
        if args.dance_fallback:
            modes = ("default", "slow", "aq1", "aq2", "screen") if cadence != 2 else ("default", "slow")
            configurations = [(mode, None, range(36, 55, 2)) for mode in modes]
        if args.dance_filter:
            configurations = [(mode, None, range(36, 49, 2))
                              for mode in ("blur-0.6", "blur-0.9", "slow-blur-0.6", "slow-blur-0.9")]
        if args.compare_profiles:
            crfs = (10, 14, 18, 22, 26, 30, 36, 42, 46, 50, 54)
            configurations = [("default", fmt, crfs) for fmt in (None, "yuva444p", "gbrap")]
            if name == "dance":
                configurations.append(("slow-blur-0.6", None, (42, 44, 45, 46, 48)))
        if name == "shto":
            configurations += [("default", fmt, (12, 16, 20, 24, 28, 32)) for fmt in ("yuva444p", "gbrap")]
        for mode, fmt, values in configurations:
            queue = list(values)
            coarse = True
            while queue:
                crf = queue.pop(0)
                result = work / "trial.webm"
                result.unlink(missing_ok=True)
                details = trial(args, result, source, ref, primary, rate.rate, span, crf, mode, fmt)
                rows.append(dict(mode=mode, pixel_format=fmt, crf=crf, **details))
                key = fmt or mode
                if (details.get("alpha_ok") and details["bytes"] <= BUDGET
                        and (key not in best or details["score"] < best[key][0])):
                    best[key] = (details["score"], rows[-1], result.read_bytes())
                if args.compare_profiles and not queue and coarse and key in best:
                    winner = best[key][1]["crf"]
                    queue.extend(q for q in range(max(0, winner - 3), winner) if q not in values)
                    coarse = False
        if name == "shto" and not args.compare_profiles:
            controls = args.output / "import"
            controls.mkdir(exist_ok=True)
            base = best["default"][2]
            for target in (65_536, 65_537):
                (controls / f"shto-profile0-{target}.webm").write_bytes(pad_segment(base, target))
            for fmt in ("yuva444p", "gbrap"):
                if fmt in best:
                    (controls / f"shto-profile1-{fmt}.webm").write_bytes(best[fmt][2])
            frames_hashes = set()
            manifest = {}
            for path in sorted(controls.glob("*.webm")):
                profile = "Profile 0" if "profile0" in path.name else "Profile 1"
                limit = Deadline(30, None)
                vp9.probe(path, rate.rate, len(ref), True, span, args.ffprobe, limit, expected_profile=profile)
                decoded = vp9.decode(path, len(ref), args.ffmpeg, limit)
                assert vp9.alpha_matches(ref, decoded, limit)
                if profile == "Profile 0":
                    frames_hashes.add(sha256(decoded.tobytes()).hexdigest())
                manifest[path.name] = dict(bytes=path.stat().st_size, profile=profile,
                                           sha256=sha256(path.read_bytes()).hexdigest(),
                                           fps=str(rate.rate), duration_ms=span)
            assert len(frames_hashes) == 1
            (controls / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        directory = args.output / "matrix-best"
        directory.mkdir(exist_ok=True)
        for key, (_, _, content) in best.items():
            (directory / f"{name}-{cadence}-{key}.webm").write_bytes(content)
    return dict(sample=name, source_sha256=sha256(public).hexdigest(), frames=len(ref),
                source_duration_ms=sum(delays), rate=str(rate.rate), trials=rows,
                best={key: x[1] for key, x in best.items()})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--dance-fallback", action="store_true")
    parser.add_argument("--dance-filter", action="store_true")
    parser.add_argument("--compare-profiles", action="store_true")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    results = []
    cases = [("dance", cadence) for cadence in (0, 1, 2)] if args.dance_fallback else [(name, 0) for name in SAMPLES]
    if args.dance_filter:
        cases = [("dance", 0)]
    if args.compare_profiles:
        cases = [(name, 0) for name in ("shto", "beercat", "catclap", "partypls", "dance")]
    for name, cadence in cases:
        results.append(run(args, name, cadence))
        print(name, results[-1]["best"], flush=True)
        (args.output / "matrix.json").write_text(json.dumps(results, indent=2), encoding="utf-8")

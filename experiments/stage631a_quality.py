"""Compare stage 2 WebMs, VP9 trials and resampling of the archived 7TV media."""

import argparse
from dataclasses import asdict
from fractions import Fraction
from hashlib import sha256
import json
from pathlib import Path
import shutil
import subprocess
import sys
from time import monotonic

import numpy as np
from PIL import Image, ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from converter import _vp9 as vp9
from converter._process import Deadline
from converter._render import Fit, open_source, source_delays
from converter._timing import grids, select_window

SAMPLES = ("shto", "dance", "partypls", "catclap", "beercat")
FLOOR_FILTER = "scale=out_color_matrix=bt709,format=yuva420p"


def raw(path, frames):
    frames.tofile(path)
    return path


def triplet(frames, data, path, ffmpeg, rate):
    """Round trip through BT.709 4:2:0 with alpha, without a video encoder."""
    planes = path.with_suffix(".yuva")
    source = ["-f", "rawvideo", "-video_size", "100x100", "-framerate", str(rate)]
    cmd = [ffmpeg, *vp9.FFMPEG_LIMITS, *source]
    try:
        subprocess.run([*cmd, "-pixel_format", "rgba", "-i", str(data), "-vf", FLOOR_FILTER,
                        "-threads", "1", "-f", "rawvideo", str(planes)], check=True, timeout=60)
        output = subprocess.run([*cmd, "-pixel_format", "yuva420p", "-i", str(planes),
                                 "-vf", "scale=in_color_matrix=bt709,format=rgba", "-threads", "1",
                                 "-f", "rawvideo", "pipe:1"], check=True, timeout=60, capture_output=True)
        result = vp9.rgba(output.stdout)
        assert result.shape == frames.shape
        return result
    finally:
        planes.unlink(missing_ok=True)


class Trial(Deadline):
    """Change one FFmpeg knob at a time in the actual core command."""

    def __init__(self, speed, lossless, filter_flags=None, full_range=False, pixel_format=None):
        super().__init__(120, None)
        self.speed = speed
        self.lossless = lossless
        self.filter_flags = filter_flags
        self.full_range = full_range
        self.pixel_format = pixel_format

    def run(self, command, **kwargs):
        if "-cpu-used" in command:
            command[command.index("-cpu-used") + 1] = str(self.speed)
            index = command.index("-vf") + 1
            scale, pixel_format = command[index].split(",", 1)
            if self.filter_flags:
                scale += f":flags={self.filter_flags}"
            if self.full_range:
                scale += ":out_range=pc"
                command[command.index("-color_range") + 1] = "pc"
            if self.pixel_format:
                pixel_format = f"format={self.pixel_format}"
                command[command.index("-pix_fmt") + 1] = self.pixel_format
                command[-1:-1] = ["-strict", "experimental"]
                if self.pixel_format == "gbrap":
                    command[command.index("-colorspace") + 1] = "rgb"
                    command[command.index("-color_range") + 1] = "pc"
            command[index] = f"{scale},{pixel_format}"
            if self.lossless:
                command[-1:-1] = ["-lossless", "1"]
        return super().run(command, **kwargs)


def composition(image, value):
    return Image.alpha_composite(Image.new("RGBA", image.size, (value, value, value, 255)), image).convert("RGB")


def panel(columns, scale=1):
    width, height = 192 * scale, 136 * scale
    panel_ = Image.new("RGB", (width * len(columns), 2 * height), "#4b4b4b")
    draw = ImageDraw.Draw(panel_)
    for column, (label, frame) in enumerate(columns):
        for row, background in enumerate((24, 244)):
            view = composition(frame, background)
            if scale > 1:
                view = view.resize((view.width * scale, view.height * scale), Image.Resampling.NEAREST)
            x, y = column * width, row * height
            draw.text((x+5, y+3), label, fill="white")
            panel_.paste(view, (x + (width - view.width) // 2, y + (height - view.height) // 2 + 5))
    return panel_


def review(folder, original, reference, alternatives, old, candidates, rate):
    for scale in (1, 2):
        stage = f"{scale}x"
        for index in (0, len(old) // 3, 2 * len(old) // 3, len(old) - 1):
            standard = Image.fromarray(reference[index])
            panel([("Original 188x128", original[index]), ("Linear Lanczos", standard),
                   ("Pillow Lanczos", alternatives["gamma"][index]), ("Linear bicubic", alternatives["bicubic"][index]),
                   ("Linear box", alternatives["box"][index])], scale).save(folder / f"scaling-{stage}-{index:03}.png")
            columns = [("Prepared RGB", standard), ("Old CRF12", Image.fromarray(old[index]))]
            columns += [(label, Image.fromarray(values[index])) for label, values in candidates.items()]
            panel(columns, scale).save(folder / f"codec-{stage}-{index:03}.png")
        frames = [panel([("Original 188x128", original[i]), ("Prepared", Image.fromarray(reference[i])),
                         ("Old CRF12", Image.fromarray(old[i])),
                         *[(name, Image.fromarray(value[i])) for name, value in candidates.items()]], scale)
                  for i in range(len(old))]
        frames[0].save(folder / f"shto-sync-{stage}.png", save_all=True, append_images=frames[1:],
                       loop=0, duration=round(1000 / rate), compress_level=4)
    for index in (0, len(old) // 3, 2 * len(old) // 3, len(old) - 1):
        def original_size(values):
            return Image.fromarray(values[index]).crop((0, 16, 100, 84)).resize(
                original[index].size, Image.Resampling.NEAREST,
            )

        panel([("Original", original[index]), ("Prepared, enlarged", original_size(reference)),
               ("Old CRF12, enlarged", original_size(old)),
               *[(label, original_size(values)) for label, values in candidates.items()]],
              2).save(folder / f"same-display-2x-{index:03}.png")


def padded(frame):
    canvas = Image.new("RGBA", (100, 100))
    canvas.paste(frame, ((100 - frame.width) // 2, (100 - frame.height) // 2))
    return canvas


def scaling(fit, source):
    from unittest.mock import patch

    size = tuple(max(1, round(side * 100 / max(source.size))) for side in source.size)
    variants = {"gamma": padded(source.resize(size, Image.Resampling.LANCZOS))}
    resize = Image.Image.resize
    for name, kernel in (("bicubic", Image.Resampling.BICUBIC), ("box", Image.Resampling.BOX)):
        with patch.object(Image.Image, "resize", lambda image, size, _filter: resize(image, size, kernel)):
            variants[name] = fit(source)
    return variants


def compare(name, args):
    folder = args.output / name
    folder.mkdir(parents=True, exist_ok=True)
    source = args.sources / f"{name}-4x.webp"
    old_path = args.old / f"{name}-core.webm"
    source_data = source.read_bytes()
    with open_source(source_data) as image:
        count = image.n_frames
        delays = source_delays(source_data, image, 0, count, 120_000)
        window = select_window(sum(delays))
        plan = grids(delays, window)[0]
        fit = Fit(image)
        originals, prepared, variants = [], [], {}
        for i in plan.indices:
            image.seek(i)
            prepared.append(np.asarray(fit(image)))
            if name == "shto":
                original = image.convert("RGBA")
                originals.append(original)
                for mode, frame in scaling(fit, original).items():
                    variants.setdefault(mode, []).append(frame)
        dimensions = image.size
    rate = plan.rate
    prepared = np.stack(prepared)
    data = raw(folder / "prepared.rgba", prepared)
    old = vp9.decode(old_path, len(prepared), args.ffmpeg, Deadline(120, None))
    alpha = bool((prepared[..., 3] < 255).any())
    display = {}
    experimental_display = None
    rows = [{"trial": "stage2", "bytes": old_path.stat().st_size,
             **asdict(vp9.quality(prepared, old, Deadline(120, None)))}]
    if name == "shto":
        for key, frames in variants.items():
            rows.append({"trial": key, **asdict(vp9.quality(prepared, np.asarray(frames), Deadline(120, None)))})
        floor = triplet(prepared, data, folder / "floor", args.ffmpeg, rate)
        rows.append({"trial": "bt709-420-roundtrip", **asdict(vp9.quality(prepared, floor, Deadline(120, None)))})
    trials = [(f"crf{crf}-cpu{speed}", crf, speed, False, None, False, None)
              for crf, speed in ((18, 4), (12, 4), (8, 4), (4, 4), (0, 4), (4, 6), (4, 2))]
    trials.extend([
        ("lossless", 0, 4, True, None, False, None),
        ("crf0-full-chroma", 0, 4, False, "bicubic+accurate_rnd+full_chroma_int+full_chroma_inp", False, None),
        ("crf0-lanczos-chroma", 0, 4, False, "lanczos+accurate_rnd+full_chroma_int+full_chroma_inp", False, None),
        ("crf0-full-range", 0, 4, False, None, True, None),
    ])
    if name == "shto":
        for format_ in ("yuva444p", "gbrap"):
            trials.extend((f"crf{crf}-{format_}", crf, 4, False, None, False, format_)
                          for crf in (8, 7, 6, 4, 3, 2, 1, 0))
    for label, crf, speed, lossless, flags, full_range, format_ in trials:
        path = folder / f"{label}.webm"
        deadline = Trial(speed, lossless, flags, full_range, format_)
        started = monotonic()
        try:
            size = vp9.encode(path, data, rate, crf, alpha, args.ffmpeg, deadline)
        except vp9.ConversionError as exc:
            rows.append(dict(trial=label, error=exc.code))
            continue
        encoded_seconds = monotonic() - started
        row = {"trial": label, "bytes": size, "encode_seconds": round(encoded_seconds, 3)}
        try:
            decoded = vp9.decode(path, len(prepared), args.ffmpeg, deadline)
            duration, fps = vp9.probe(path, rate, len(prepared), alpha, window.end_ms-window.start_ms,
                                      args.ffprobe, deadline, expected_profile="Profile 1" if format_ else "Profile 0")
            row.update(asdict(vp9.quality(prepared, decoded, deadline)))
            row.update(fps=fps, duration_ms=duration, alpha_ok=vp9.alpha_matches(prepared, decoded, deadline),
                       fits_budget=size <= 250_000, total_seconds=round(monotonic() - started, 3))
            if name == "shto" and label in {"crf4-cpu4", "lossless", "crf0-full-range"} and size <= 250_000:
                display[label] = decoded
            if format_ and row["fits_budget"] and row["alpha_ok"]:
                score = (row["dark_mae"] + row["light_mae"]) / 2 + row["alpha_mae"] * 0.25
                if experimental_display is None or score < experimental_display[0]:
                    experimental_display = score, label, decoded
        except vp9.ConversionError as exc:
            row["error"] = exc.code
        rows.append(row)
    shutil.copyfile(source, folder / "original.webp")
    shutil.copyfile(old_path, folder / "stage2.webm")
    if name == "shto":
        shutil.copyfile(args.sources / "shto-4x.gif", folder / "original.gif")
        review(folder, originals, prepared, variants, old, display, rate)
        if experimental_display and "lossless" in display:
            _, label, decoded = experimental_display
            def experimental_panel(index, scale):
                return panel([("Prepared RGB", Image.fromarray(prepared[index])),
                              ("Old CRF12", Image.fromarray(old[index])),
                              ("Review candidate", Image.fromarray(display["lossless"][index])),
                              (label + " experimental", Image.fromarray(decoded[index]))], scale)

            for index in (0, len(old) // 3, 2 * len(old) // 3, len(old) - 1):
                experimental_panel(index, 2).save(folder / f"experimental-2x-{index:03}.png")
            panels = [experimental_panel(index, 1) for index in range(len(old))]
            panels[0].save(folder / "experimental-sync-1x.png", save_all=True, append_images=panels[1:],
                           duration=round(1000 / rate), loop=0, compress_level=4)
    else:
        data.unlink()
    for file in folder.glob("*.probe.json"):
        file.unlink()
    return dict(name=name, original_size=dimensions, original_frames=count, source_duration_ms=sum(delays),
                prepared_frames=len(prepared), rate=str(rate), raw_bytes=prepared.nbytes,
                source_sha256=sha256(source_data).hexdigest(), trials=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", type=Path)
    parser.add_argument("old", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--ffmpeg", default="ffmpeg")
    parser.add_argument("--ffprobe", default="ffprobe")
    parser.add_argument("--samples", nargs="+", choices=SAMPLES, default=SAMPLES)
    args = parser.parse_args()
    report = [compare(name, args) for name in args.samples]
    (args.output / "codec-and-scaling.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    if "shto" in args.samples:
        sample = args.output / "shto"
        experimental = (
            '<details><summary>Экспериментальный профиль без субдискретизации</summary>'
            '<img src="experimental-sync-1x.png" alt="Сравнение профилей"></details>'
            if (sample / "experimental-sync-1x.png").is_file() else ""
        )
        (sample / "index.html").write_text(
            f"""<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>7TG — сравнение SHTO</title>
<style>body{{font:16px system-ui;margin:2rem}}img{{max-width:100%;image-rendering:pixelated}}details{{margin:1rem 0}}</style>
<h1>Сравнение SHTO</h1>
<p>Верхняя строка показывает тёмный фон, нижняя — светлый. Кадры синхронизированы.</p>
<details open><summary>Анимация в натуральном размере</summary><img src="shto-sync-1x.png" alt="Сравнение 1×"></details>
<details><summary>Анимация при одинаковом увеличении 2×</summary><img src="shto-sync-2x.png" alt="Сравнение 2×"></details>
<details><summary>Одинаковая величина изображения</summary><img src="same-display-2x-036.png" alt="Сравнение деталей"></details>
<details><summary>Способы масштабирования</summary><img src="scaling-2x-036.png" alt="Сравнение ресайзеров"></details>
{experimental}
</html>""",
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()

"""Build an offline review gallery with synchronized stills and motion strips."""

import argparse
from html import escape
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from media import load_image, probe_video, resized

CELL = 114
SIDE = 100
FONTS = ("segoeui.ttf", "DejaVuSans.ttf")


def font(size):
    for candidate in FONTS:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def tile(frame, color):
    background = Image.new("RGBA", (SIDE, SIDE), color)
    background.alpha_composite(frame)
    return background.convert("RGB")


def summary(row):
    if not row:
        return ""
    kbytes = row.get("bytes", 0) / 1024
    fps = row.get("fps")
    return f"{kbytes:.1f} KiB" + (f" / {fps:.1f} FPS" if fps else "")


def panel(path, name, columns, times):
    width = 210 + CELL * len(times)
    height = 70 + (SIDE + 18) * 2 * len(columns) + 10
    canvas = Image.new("RGB", (width, height), "#e9ebf2")
    draw = ImageDraw.Draw(canvas)
    draw.text((12, 8), name, font=font(24), fill="#171b35")
    for i, time in enumerate(times):
        draw.text((219 + i * CELL, 44), f"{time / 1000:.2f} s", font=font(15), fill="#505672")
    for index, (label, row, clip) in enumerate(columns):
        y = 68 + index * 2 * (SIDE + 18)
        draw.text((12, y + 5), label, font=font(16), fill="#171b35")
        draw.text((12, y + 30), summary(row), font=font(14), fill="#505672")
        for i, frame in enumerate(clip.at(times)):
            for offset, color in enumerate(("#181818", "#f4f4f4")):
                canvas.paste(tile(frame, color), (210 + i * CELL, y + offset * (SIDE + 18)))
    canvas.save(path)


def motion(path, columns, horizon, background):
    count = min(90, max(1, round(horizon * 0.03)))
    steps = [round(i * horizon / count) for i in range(count + 1)]
    tracks = [clip.at([(a + b) / 2 for a, b in zip(steps, steps[1:])]) for _, _, clip in columns]
    frames = []
    for group in zip(*tracks):
        image = Image.new("RGB", (len(group) * CELL, 136), "#e9ebf2")
        draw = ImageDraw.Draw(image)
        for index, (frame, (label, _, _)) in enumerate(zip(group, columns)):
            image.paste(tile(frame, background), (index * CELL + 7, 28))
            draw.text((index * CELL + 7, 7), label, font=font(13), fill="#171b35")
        frames.append(image)
    frames[0].save(path, save_all=True, append_images=frames[1:], loop=0,
                   duration=[b - a for a, b in zip(steps, steps[1:])])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("experiments/artifacts"))
    args = parser.parse_args()
    root = args.output
    gallery = root / "gallery"
    gallery.mkdir(exist_ok=True)
    manifest = json.loads((root / "samples-manifest.json").read_text(encoding="utf-8"))
    bundle = json.loads((root / "results.json").read_text(encoding="utf-8"))
    refs = {r["sample"]: r for r in bundle["references"]}
    outputs = {(r["sample"], r["mode"]): r for r in bundle["outputs"]}
    sections = []
    for sample in manifest["samples"]:
        key = sample["key"]
        if key not in refs:
            continue
        ref = refs[key]
        title = escape(sample["name"])
        source_meta = sample["downloaded"][ref["source"]]
        source = root / source_meta["file"]
        horizon = ref["target_duration_ms"]
        reference = resized(load_image(source), "linear")
        columns = [("7TV fit", source_meta, reference)]
        labels = {
            "legacy": "Baseline", "fixed32": "Fixed CRF 32", "adaptive64": "Adaptive 64",
            "adaptive": "Adaptive 250", "linear": "Linear WebP", "lanczos": "Lanczos WebP",
            "bilinear": "Bilinear WebP", "nearest": "Nearest WebP", "lossy85": "WebP q85",
        }
        modes = ("legacy", "fixed32", "adaptive64", "adaptive") if horizon else (
            "legacy", "lanczos", "linear", "bilinear", "nearest", "lossy85"
        )
        for mode in modes:
            row = outputs[(key, mode)]
            if "file" not in row or row.get("error"):
                continue
            path = root / row["file"]
            clip = probe_video(path)[0] if path.suffix == ".webm" else load_image(path)
            columns.append((labels[mode], row, clip))
        png = f"{key}-stills.png"
        panel(gallery / png, sample["name"], columns,
              [horizon * f for f in (0.04, 0.18, 0.37, 0.56, 0.75, 0.94)] if horizon else [0])
        motion_html = ""
        if horizon:
            light = f"{key}-light.png"
            dark = f"{key}-dark.png"
            motion_columns = [column for column in columns if column[0] in ("7TV fit", "Baseline", "Adaptive 250")]
            motion(gallery / light, motion_columns, horizon, "#f4f4f4")
            motion(gallery / dark, motion_columns, horizon, "#181818")
            motion_html = f'<div class="motion"><img loading="lazy" src="{light}" alt="Светлый фон"><img loading="lazy" src="{dark}" alt="Тёмный фон"></div>'
        links = [f'<a href="../{escape(source_meta["file"])}">Исходник {ref["source"]}</a>']
        links.extend(f'<a href="../{escape(row["file"])}">{escape(label)}</a>'
                     for label, row, _ in columns[1:])
        source_time = f' · исходник {ref["duration_ms"] / 1000:.2f} с · сравнение {horizon / 1000:.2f} с' if horizon else ""
        sections.append(
            f'<section><h2>{title}</h2><p>{escape(sample["role"])} · {ref["width"]}×{ref["height"]}{source_time}</p>'
            f'{motion_html}<details><summary>Кадры на одинаковых отметках времени</summary>'
            f'<img loading="lazy" src="{png}" alt="Сравнение кадров {title}"></details>'
            f'<p class="links">{" ".join(links)}</p></section>'
        )
    page = """<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>Сравнение конвертации 7TG</title><style>
body{margin:32px auto;padding:0 24px;max-width:1024px;font:16px/1.48 system-ui;color:#171b35;background:#edf0f8}
section{border-top:1px solid #bcc4d8;padding:20px 0}h2{margin:0}p{margin:.5rem 0 1rem}
img{max-width:100%;height:auto}details>img{display:block;margin-top:.5rem}
.motion,.links{display:flex;gap:1rem;flex-wrap:wrap}.motion img{max-width:min(100%,342px)}
</style><h1>Сравнение конвертации 7TG</h1>
<p>7TV fit — исходник с пропорциональным вписыванием в холст. Полноразмерные файлы доступны под каждой карточкой.
В зацикленных превью кадры синхронизированы по времени источника, длинный результат показан в этом окне,
а короткий удерживает последний кадр. Для проверки точных границ и частоты используйте исходные файлы и results.csv.</p>
<p>Превью содержат быстрое движение. Откройте PNG с кадрами для просмотра без анимации.</p>
"""
    (gallery / "index.html").write_text(page + "\n".join(sections) + "</html>", encoding="utf-8")


if __name__ == "__main__":
    main()

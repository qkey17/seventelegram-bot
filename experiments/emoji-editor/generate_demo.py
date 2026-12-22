"""Generate original demo stickers for the editor. Requires the existing 7TG runtime."""
import json
from pathlib import Path
import tempfile

from PIL import Image, ImageDraw

from converter.core import convert

DESTINATION = Path(__file__).resolve().parents[2] / "editor/web"
COLORS = [
    ("wave", "Привет!", "👋", "#ffb74f", "#ef8b3e"),
    ("orbit", "Лунный друг", "🌙", "#a88afa", "#8063e4"),
    ("leaf", "Лесной гость", "🌿", "#8adba7", "#60b98c"),
    ("spark", "Искра", "✨", "#ffe17e", "#f8b446"),
    ("peach", "Розовые щёки", "😊", "#ff99b3", "#ec6b97"),
    ("wink", "Подмигнул", "😉", "#9bcaff", "#6aa2f5"),
    ("mellow", "Тихий час", "😴", "#c3a2f4", "#9d75e6"),
    ("pop", "Ура!", "🙌", "#64ddcf", "#43b8be"),
    ("berry", "Ягода", "🍓", "#ff8594", "#ef617a"),
    ("music", "В ритме", "🎵", "#99a6fb", "#7280ed"),
    ("cloud", "Облачко", "☁️", "#a7dff6", "#79b4f2"),
    ("puff", "Бух", "💥", "#ffd590", "#f5a66b"),
]


def art(index, base, shadow, shift=0):
    picture = Image.new("RGBA", (200, 200))
    draw = ImageDraw.Draw(picture)
    ink = "#332840"
    if index in {1, 2, 4, 8}:
        draw.rounded_rectangle((59, 22, 86, 79), radius=13, fill=shadow)
        draw.rounded_rectangle((116, 22, 143, 79), radius=13, fill=shadow)
    if index in {3, 7, 11}:
        draw.polygon([(100, 16), (118, 54), (167, 32), (159, 77), (191, 100), (158, 124), (172, 168),
                      (125, 153), (100, 186), (76, 153), (29, 171), (42, 124), (12, 100), (45, 76),
                      (33, 34), (79, 54)], fill=shadow)
    elif index in {0, 5, 9, 10}:
        draw.ellipse((6, 74, 66, 134), fill=shadow)
        draw.ellipse((136, 75, 194, 135), fill=shadow)
    draw.ellipse((36, 45, 166, 171), fill=shadow)
    draw.ellipse((36, 38, 166, 163), fill=base)
    draw.arc((48, 49, 152, 153), 205, 263, fill="#ffffffb8", width=7)
    for eye in (76, 126):
        if index in {5, 6} and eye == 126 or index == 6:
            draw.arc((eye - 10, 93, eye + 10, 108), 195, 345, fill=ink, width=6)
        else:
            draw.ellipse((eye - 7 + shift, 91, eye + 7 + shift, 111), fill=ink)
            draw.ellipse((eye - 3 + shift, 93, eye + shift, 97), fill="#fffdf8")
    draw.ellipse((53, 115, 70, 121), fill=shadow)
    draw.ellipse((132, 115, 149, 121), fill=shadow)
    if index in {0, 3, 7, 11}:
        draw.rounded_rectangle((89, 113, 114, 135), radius=11, fill=ink)
        draw.ellipse((95, 126, 108, 134), fill="#ee8fa4")
    else:
        draw.arc((87, 106, 116, 133), 9, 167, fill=ink, width=5)
    return picture.resize((100, 100), Image.Resampling.LANCZOS)


def main():
    items = []
    assets = DESTINATION / "demo"
    assets.mkdir(parents=True, exist_ok=True)
    for index, (key, name, label, fill, shadow) in enumerate(COLORS):
        poster = key + ".webp"
        frames = art(index, fill, shadow)
        frames.save(assets / poster, "WEBP", lossless=True)
        file = poster
        if index in {0, 3, 7, 9}:
            with tempfile.TemporaryDirectory(prefix="7tg-demo-") as temp:
                root = Path(temp)
                sequence = [art(index, fill, shadow, shift) for shift in (0, 2, 4, 6, 4, 2, 0, -2, -4, -2)]
                sequence[0].save(root / "input.webp", "WEBP", save_all=True, append_images=sequence[1:],
                                 duration=100, loop=0, lossless=True)
                generated = convert(root / "input.webp", root)
                file = key + ".webm"
                (assets / file).write_bytes(generated.path.read_bytes())
        items.append({"key": key, "name": name, "file": file, "poster": poster, "emojis": [label],
                      "animated": file.endswith(".webm")})
    (DESTINATION / "demo.json").write_text(json.dumps({"items": items}, ensure_ascii=False, indent=2) + "\n",
                                          encoding="utf8")


if __name__ == "__main__":
    main()

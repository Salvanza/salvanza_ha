"""Draw the integration's brand icon (a stored-archive box with an arrow into it). No third-party marks."""

from pathlib import Path

from PIL import Image, ImageDraw

OUT = Path(__file__).resolve().parent.parent / "custom_components" / "salvanza_pbs_backup" / "brand"
OUT.mkdir(parents=True, exist_ok=True)


def draw(size: int) -> Image.Image:
    s = size / 256
    im = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((8 * s, 8 * s, 248 * s, 248 * s), radius=52 * s, fill=(11, 94, 168, 255))
    # box
    d.rounded_rectangle((52 * s, 112 * s, 204 * s, 206 * s), radius=14 * s, fill=(255, 255, 255, 255))
    d.rectangle((52 * s, 112 * s, 204 * s, 138 * s), fill=(206, 226, 244, 255))
    d.rounded_rectangle((104 * s, 150 * s, 152 * s, 166 * s), radius=8 * s, fill=(11, 94, 168, 255))
    # arrow down into the box
    d.rectangle((118 * s, 40 * s, 138 * s, 98 * s), fill=(255, 209, 102, 255))
    d.polygon([(96 * s, 92 * s), (160 * s, 92 * s), (128 * s, 126 * s)], fill=(255, 209, 102, 255))
    return im


draw(256).save(OUT / "icon.png")
draw(512).save(OUT / "icon@2x.png")
print("icons written to", OUT)

#!/usr/bin/env python3
"""Render FCArates.pdf with a labeled fractional coordinate grid for exact OCR calibration."""

from __future__ import annotations

import sys
from pathlib import Path

import pypdfium2 as pdfium
from PIL import Image, ImageDraw, ImageFont

PDF_PATH = Path("data/bootstrap/temp-working/FCArates.pdf")
OUT_DIR = Path("debug_output")


def get_font(size: int = 18) -> ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def draw_full_grid(img: Image.Image) -> Image.Image:
    out = img.copy().convert("RGB")
    draw = ImageDraw.Draw(out)
    w, h = out.size
    font = get_font(18)

    # Minor grid lines every 0.01 (1%)
    for i in range(1, 100):
        frac = i / 100.0
        if i % 5 == 0:
            continue
        x = int(w * frac)
        y = int(h * frac)
        draw.line([(x, 0), (x, h)], fill=(180, 220, 255), width=1)
        draw.line([(0, y), (w, y)], fill=(180, 220, 255), width=1)

    # Major grid lines every 0.05 (5%) with labels
    for i in range(5, 100, 5):
        frac = i / 100.0
        label = f"{frac:.2f}"
        x = int(w * frac)
        y = int(h * frac)
        draw.line([(x, 0), (x, h)], fill=(220, 30, 30), width=2)
        draw.line([(0, y), (w, y)], fill=(220, 30, 30), width=2)

        draw.rectangle([x + 2, 4, x + 52, 26], fill=(255, 255, 255))
        draw.text((x + 4, 5), label, fill=(200, 0, 0), font=font)
        draw.rectangle([x + 2, h - 28, x + 52, h - 4], fill=(255, 255, 255))
        draw.text((x + 4, h - 26), label, fill=(200, 0, 0), font=font)

        draw.rectangle([4, y + 2, 54, y + 24], fill=(255, 255, 255))
        draw.text((6, y + 3), label, fill=(200, 0, 0), font=font)
        draw.rectangle([w - 56, y + 2, w - 4, y + 24], fill=(255, 255, 255))
        draw.text((w - 54, y + 3), label, fill=(200, 0, 0), font=font)

    return out


def draw_zoomed_table_grid(
    img: Image.Image,
    x_min: float = 0.25,
    x_max: float = 0.95,
    y_min: float = 0.15,
    y_max: float = 0.72,
) -> Image.Image:
    w, h = img.size
    crop_box = (int(w * x_min), int(h * y_min), int(w * x_max), int(h * y_max))
    zoom = img.crop(crop_box).convert("RGB")
    draw = ImageDraw.Draw(zoom)
    zw, zh = zoom.size
    font = get_font(16)

    # Draw vertical lines every 0.01 in full-page coordinates, label every 0.02
    for i in range(int(x_min * 100), int(x_max * 100) + 1):
        frac = i / 100.0
        px = int((frac * w) - crop_box[0])
        if px < 0 or px >= zw:
            continue
        is_major = (i % 2 == 0)
        color = (220, 30, 30) if is_major else (160, 210, 255)
        width = 2 if is_major else 1
        draw.line([(px, 0), (px, zh)], fill=color, width=width)
        if is_major:
            label = f"{frac:.2f}"
            draw.rectangle([px + 2, 2, px + 44, 22], fill=(255, 255, 255))
            draw.text((px + 3, 3), label, fill=(200, 0, 0), font=font)
            draw.rectangle([px + 2, zh - 24, px + 44, zh - 2], fill=(255, 255, 255))
            draw.text((px + 3, zh - 22), label, fill=(200, 0, 0), font=font)

    # Draw horizontal lines every 0.01 in full-page coordinates, label every 0.02
    for j in range(int(y_min * 100), int(y_max * 100) + 1):
        frac = j / 100.0
        py = int((frac * h) - crop_box[1])
        if py < 0 or py >= zh:
            continue
        is_major = (j % 2 == 0)
        color = (220, 30, 30) if is_major else (160, 210, 255)
        width = 2 if is_major else 1
        draw.line([(0, py), (zw, py)], fill=color, width=width)
        if is_major:
            label = f"{frac:.2f}"
            draw.rectangle([2, py + 2, 44, py + 22], fill=(255, 255, 255))
            draw.text((3, py + 3), label, fill=(200, 0, 0), font=font)
            draw.rectangle([zw - 46, py + 2, zw - 2, py + 22], fill=(255, 255, 255))
            draw.text((zw - 44, py + 3), label, fill=(200, 0, 0), font=font)

    return zoom


def main() -> int:
    if not PDF_PATH.exists():
        print(f"ERROR: {PDF_PATH} not found. Upload FCArates.pdf there first.")
        return 1

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    doc = pdfium.PdfDocument(str(PDF_PATH))
    try:
        page = doc[0]
        textpage = page.get_textpage()
        native_text = textpage.get_text_range().strip()
        print(f"PDF pages: {len(doc)} | Native text length: {len(native_text)}")
        print(f"Native text preview: {native_text[:200]!r}")

        bitmap = page.render(scale=3.0)
        img = bitmap.to_pil().convert("RGB")
        page.close()
    finally:
        doc.close()

    print(f"Rendered image size at scale=3.0: {img.width}x{img.height}")

    full_grid = draw_full_grid(img)
    zoom_grid = draw_zoomed_table_grid(img)

    full_path = OUT_DIR / "fcarates_full_grid.png"
    zoom_path = OUT_DIR / "fcarates_zoom_grid.png"
    full_grid.save(full_path)
    zoom_grid.save(zoom_path)
    print(f"Saved {full_path} and {zoom_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

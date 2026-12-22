"""Coordinate grid overlay for `inspect` zoom crops.

The planner sees 0-1000 grid coordinates, but a plain zoom crop gives it no
scale reference: small icons (tray, taskbar) are only ~2 grid units apart, so
small models drift by one icon. Drawing labelled 0-1000 grid lines on every
zoom crop lets the model read the target's grid coordinate directly from the
tick labels instead of guessing from proportions.
"""

from __future__ import annotations


def _pick_step(span: float, px_per_grid: float, min_px: float) -> int:
    for step in (5, 10, 20, 25, 50, 100, 200, 250, 500):
        if step * px_per_grid >= min_px and span / step <= 12:
            return step
    return 500


def add_grid_overlay(crop, box, frame_w: int, frame_h: int):
    """Return crop with a top/left coordinate ruler and faint grid lines."""
    from PIL import Image, ImageDraw, ImageFont

    left, top, right, bottom = box
    W, H = crop.size
    pad_left, pad_top = 34, 16
    canvas = Image.new("RGB", (W + pad_left, H + pad_top), (248, 248, 248))
    canvas.paste(crop.convert("RGB"), (pad_left, pad_top))
    d = ImageDraw.Draw(canvas, "RGBA")
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 11)
    except Exception:
        font = ImageFont.load_default()

    gx0, gx1 = left / max(1, frame_w) * 1000.0, right / max(1, frame_w) * 1000.0
    gy0, gy1 = top / max(1, frame_h) * 1000.0, bottom / max(1, frame_h) * 1000.0
    if gx1 <= gx0 or gy1 <= gy0:
        return crop
    sx = W / (gx1 - gx0)
    sy = H / (gy1 - gy0)
    stepx = _pick_step(gx1 - gx0, sx, 45.0)
    stepy = _pick_step(gy1 - gy0, sy, 18.0)

    g = (int(gx0 // stepx) + (0 if gx0 % stepx == 0 else 1)) * stepx
    while g <= gx1 + 1e-6:
        x = pad_left + (g - gx0) * sx
        d.line([(x, pad_top), (x, pad_top + H)], fill=(255, 70, 70, 95), width=1)
        d.line([(x, pad_top - 3), (x, pad_top)], fill=(200, 0, 0, 255), width=1)
        text = str(g)
        tw = d.textlength(text, font=font)
        d.text((min(max(x - tw / 2, 0), W + pad_left - tw), 1), text, fill=(180, 0, 0), font=font)
        g += stepx

    g = (int(gy0 // stepy) + (0 if gy0 % stepy == 0 else 1)) * stepy
    while g <= gy1 + 1e-6:
        y = pad_top + (g - gy0) * sy
        d.line([(pad_left, y), (pad_left + W, y)], fill=(70, 120, 255, 95), width=1)
        text = str(g)
        d.text((pad_left - 3 - d.textlength(text, font=font), y - 6), text, fill=(0, 60, 180), font=font)
        g += stepy

    return canvas

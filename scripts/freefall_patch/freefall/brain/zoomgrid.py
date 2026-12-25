"""Coordinate grid overlay for `inspect` zoom crops.

The planner sees 0-1000 grid coordinates, but a plain zoom crop gives it no
scale reference: small icons (tray, taskbar), colour swatches and switches are
only ~10-25 grid units wide. Drawing labelled 0-1000 grid lines on every zoom
crop — plus the cyan cursor crosshair ring at the exact mouse hotspot — lets
the model read the target's grid coordinate AND measure its offset relative
to where the mouse actually landed, instead of guessing from proportions.
"""

from __future__ import annotations


def _pick_step(span: float, px_per_grid: float, min_px: float) -> int:
    for step in (5, 10, 20, 25, 50, 100, 200, 250, 500):
        if step * px_per_grid >= min_px and span / step <= 12:
            return step
    return 500


def add_grid_overlay(crop, box, frame_w: int, frame_h: int, cursor_grid: tuple[int, int] | None = None):
    """Return crop with a top/left coordinate ruler, faint grid lines and an
    optional cyan crosshair ring at the current mouse hotspot (grid coords).

    Also sets ``canvas.info['grid_label']`` with the exact grid range shown so
    callers can tell the model in plain grid numbers (not screenshot pixels).
    """
    from PIL import Image, ImageDraw, ImageFont

    left, top, right, bottom = box
    W, H = crop.size
    pad_left, pad_top = 42, 20
    canvas = Image.new("RGB", (W + pad_left, H + pad_top), (248, 248, 248))
    canvas.paste(crop.convert("RGB"), (pad_left, pad_top))
    d = ImageDraw.Draw(canvas, "RGBA")
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/arialbd.ttf", 12)
    except Exception:
        try:
            font = ImageFont.truetype("C:/Windows/Fonts/arial.ttf", 12)
        except Exception:
            font = ImageFont.load_default()

    gx0, gx1 = left / max(1, frame_w) * 1000.0, right / max(1, frame_w) * 1000.0
    gy0, gy1 = top / max(1, frame_h) * 1000.0, bottom / max(1, frame_h) * 1000.0
    if gx1 <= gx0 or gy1 <= gy0:
        return crop
    sx = W / (gx1 - gx0)
    sy = H / (gy1 - gy0)
    stepx = _pick_step(gx1 - gx0, sx, 50.0)
    stepy = _pick_step(gy1 - gy0, sy, 22.0)

    g = (int(gx0 // stepx) + (0 if gx0 % stepx == 0 else 1)) * stepx
    while g <= gx1 + 1e-6:
        x = pad_left + (g - gx0) * sx
        # Faint line so it does not obscure the target colour underneath
        d.line([(x, pad_top), (x, pad_top + H)], fill=(255, 50, 50, 65), width=1)
        d.line([(x, pad_top - 4), (x, pad_top)], fill=(180, 0, 0, 255), width=2)
        text = str(g)
        tw = d.textlength(text, font=font)
        d.text((min(max(x - tw / 2, 0), W + pad_left - tw), 2), text, fill=(190, 0, 0), font=font)
        g += stepx

    g = (int(gy0 // stepy) + (0 if gy0 % stepy == 0 else 1)) * stepy
    while g <= gy1 + 1e-6:
        y = pad_top + (g - gy0) * sy
        d.line([(pad_left, y), (pad_left + W, y)], fill=(40, 100, 255, 65), width=1)
        text = str(g)
        d.text((pad_left - 4 - d.textlength(text, font=font), y - 7), text, fill=(0, 50, 180), font=font)
        g += stepy

    if cursor_grid is not None:
        cgx, cgy = cursor_grid
        if gx0 <= cgx <= gx1 and gy0 <= cgy <= gy1:
            cx = pad_left + (cgx - gx0) * sx
            cy = pad_top + (cgy - gy0) * sy
            r = 14
            draw_x, draw_y = cx, cy
            d.ellipse((draw_x - r - 2, draw_y - r - 2, draw_x + r + 2, draw_y + r + 2), outline=(0, 0, 0, 255), width=3)
            d.ellipse((draw_x - r, draw_y - r, draw_x + r, draw_y + r), outline=(0, 230, 255, 255), width=3)
            d.ellipse((draw_x - 3, draw_y - 3, draw_x + 3, draw_y + 3), fill=(0, 230, 255, 255), outline=(0, 0, 0, 255))
            d.line((draw_x - r - 8, draw_y, draw_x - r // 2, draw_y), fill=(0, 230, 255, 255), width=3)
            d.line((draw_x + r // 2, draw_y, draw_x + r + 8, draw_y), fill=(0, 230, 255, 255), width=3)
            d.line((draw_x, draw_y - r - 8, draw_x, draw_y - r // 2), fill=(0, 230, 255, 255), width=3)
            d.line((draw_x, draw_y + r // 2, draw_x, draw_y + r + 8), fill=(0, 230, 255, 255), width=3)

    canvas.info["grid_label"] = f"grid x={round(gx0)}..{round(gx1)}, y={round(gy0)}..{round(gy1)} (0-1000 grid)"
    return canvas

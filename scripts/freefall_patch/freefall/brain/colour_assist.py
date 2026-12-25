"""Local pixel colour grounding & self-check (pure PIL + stdlib, ~10 ms, zero extra deps).

Vision models often confuse PowerPoint's dark red / standard bright red / orange
swatches by 10-20 grid units, or miss a swatch by half its width and never notice
that the crosshair is sitting on orange. This helper reads the ACTUAL RGB pixels
in the screenshot at the mouse crosshair hotspot, names that colour, and — when
the user's task mentions a colour — locates the exact grid centres of matching
solid colour swatches nearby so the model gets a precise, code-verified target
instead of a guess.
"""

from __future__ import annotations

import colorsys
import io
from typing import Iterable


def _patch_rgb(im, x: float, y: float, rad: int = 3) -> tuple[int, int, int]:
    """Median-ish average RGB in a (2*rad+1)^2 patch around pixel (x, y)."""
    W, H = im.size
    xi, yi = int(round(x)), int(round(y))
    if xi < 0 or yi < 0 or xi >= W or yi >= H:
        return (0, 0, 0)
    px = im.load()
    rs, gs, bs, n = 0, 0, 0, 0
    for yy in range(max(0, yi - rad), min(H, yi + rad + 1)):
        for xx in range(max(0, xi - rad), min(W, xi + rad + 1)):
            r, g, b = px[xx, yy][:3]
            rs += r
            gs += g
            bs += b
            n += 1
    return (rs // max(1, n), gs // max(1, n), bs // max(1, n))


def classify_colour(rgb: tuple[int, int, int]) -> tuple[str, str]:
    """Return (english_key, chinese_desc) for an RGB colour."""
    r, g, b = [v / 255.0 for v in rgb]
    h, l, s = colorsys.rgb_to_hls(r, g, b)
    h = h % 1.0
    mx = max(rgb)
    mn = min(rgb)
    sat = 0.0 if mx == 0 else (mx - mn) / float(mx)
    if mx < 40:
        return ("black", "黑色")
    if sat < 0.14:
        if mx > 225:
            return ("white", "白色")
        if mx > 170:
            return ("light grey", "浅灰色")
        return ("grey", "灰色")
    if h < 0.033 or h >= 0.965:
        if sat > 0.55 and mx > 195 and rgb[1] < 70:
            return ("bright red", "亮纯红(标准红)")
        return ("dark red", "暗红/深红")
    if h < 0.105:
        return ("orange", "橙色")
    if h < 0.185:
        return ("yellow", "黄色")
    if h < 0.45:
        return ("green", "绿色")
    if h < 0.72:
        return ("blue", "蓝色")
    return ("purple", "紫色")


def _target_predicate(text: str):
    """Map the user's requested colour wording to (label_en, label_zh, predicate)."""
    t = str(text or "")
    # Order matters: check specific dark red / orange-red before generic 红色
    if any(w in t for w in ("深红", "暗红", "酒红", "枣红")):
        return ("dark red", "深红/暗红", lambda rgb: (lambda k: k == "dark red")(classify_colour(rgb)[0]) and rgb[0] > 80)
    if "橙红" in t or "橘红" in t:
        return ("orange", "橙红/橙色", lambda rgb: classify_colour(rgb)[0] == "orange")
    if "红" in t:
        # Default Chinese "红色" in Office standard palette = bright pure red (2nd swatch)
        return ("bright red", "亮纯红(标准红)", lambda rgb: rgb[0] >= 195 and rgb[1] <= 65 and rgb[2] <= 65)
    if "橙" in t or "橘" in t:
        return ("orange", "橙色", lambda rgb: classify_colour(rgb)[0] == "orange")
    if "黄" in t:
        return ("yellow", "黄色", lambda rgb: classify_colour(rgb)[0] == "yellow")
    if "绿" in t:
        return ("green", "绿色", lambda rgb: classify_colour(rgb)[0] == "green")
    if "蓝" in t:
        return ("blue", "蓝色", lambda rgb: classify_colour(rgb)[0] == "blue")
    if "紫" in t:
        return ("purple", "紫色", lambda rgb: classify_colour(rgb)[0] == "purple")
    if "黑" in t:
        return ("black", "黑色", lambda rgb: max(rgb) <= 40)
    if "白" in t:
        return ("white", "白色", lambda rgb: min(rgb) >= 230)
    return None


def _find_swatches(im, pred, min_swatch_px: int = 14, step: int = 2) -> list[tuple[float, float, int]]:
    """Find centres of solid colour rectangles matching `pred`.

    Downsample-scan on a coarse grid, group matching sample points into clusters
    (4-neighbour connected components on the coarse lattice), then compute each
    cluster's bounding-box centre and verify the centre pixel matches `pred`.
    Returns [(cx_px, cy_px, approx_area_px2), ...] sorted by area desc.
    """
    W, H = im.size
    px = im.load()
    cols = list(range(0, W, step))
    rows = list(range(0, H, step))
    nc, nr = len(cols), len(rows)
    grid = bytearray(nc * nr)
    for ri, yy in enumerate(rows):
        for ci, xx in enumerate(cols):
            if pred(px[xx, yy][:3]):
                grid[ri * nc + ci] = 1
    seen = bytearray(nc * nr)
    clusters = []
    for ri in range(nr):
        for ci in range(nc):
            idx = ri * nc + ci
            if not grid[idx] or seen[idx]:
                continue
            # BFS flood fill
            q = [(ci, ri)]
            seen[idx] = 1
            cmin = cmax = ci
            rmin = rmax = ri
            while q:
                x, y = q.pop()
                if x < cmin:
                    cmin = x
                if x > cmax:
                    cmax = x
                if y < rmin:
                    rmin = y
                if y > rmax:
                    rmax = y
                for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    nx_, ny_ = x + dx, y + dy
                    if 0 <= nx_ < nc and 0 <= ny_ < nr:
                        nidx = ny_ * nc + nx_
                        if grid[nidx] and not seen[nidx]:
                            seen[nidx] = 1
                            q.append((nx_, ny_))
            span_c = (cmax - cmin + 1) * step
            span_r = (rmax - rmin + 1) * step
            # Solid swatches are roughly square-ish and not hair-thin
            area = span_c * span_r
            if span_c >= min_swatch_px and span_r >= min_swatch_px * 0.6 and area >= 280 and span_r <= 200:
                cx = (cols[cmin] + cols[cmax]) / 2.0
                cy = (rows[rmin] + rows[rmax]) / 2.0
                # Verify centre is solid target colour (not an outline ring)
                if pred(_patch_rgb(im, cx, cy, rad=2)):
                    clusters.append((cx, cy, area))
    # De-duplicate centres within 8 px, keep larger
    clusters.sort(key=lambda t: -t[2])
    dedup = []
    for c in clusters:
        if all(abs(c[0] - d[0]) > 8 or abs(c[1] - d[1]) > 8 for d in dedup):
            dedup.append(c)
    return dedup


def _find_swatch_row_near_cursor(im, cx: float, cy: float, frame_w: int, frame_h: int,
                                 space: str) -> list[tuple[float, float, tuple[int, int, int]]]:
    """Detect a horizontal row of evenly-spaced small colour squares (like Office
    标准色 10-swatch palette) near the cursor, returning [(centre_x, centre_y, rgb)]
    ordered left-to-right. Pure pixel geometry, immune to monitor colour shifts."""
    W, H = im.size
    px = im.load()
    # Candidate saturated pixels within ±180 grid X and ±60 grid Y of cursor
    span_x = int(frame_w * (0.20 if space == "norm1000" else 0.20))
    span_y = int(frame_h * (0.08 if space == "norm1000" else 0.08))
    x0, x1 = max(0, int(cx - span_x)), min(W - 2, int(cx + span_x))
    y0, y1 = max(0, int(cy - span_y)), min(H - 2, int(cy + span_y))

    def is_swatch_col(r, g, b):
        mx, mn = max(r, g, b), min(r, g, b)
        if mx < 50:
            # allow dark/black swatch only if near solid dark
            return mx < 35
        return (mx - mn) > 45 or mx < 45

    # Find horizontal runs of swatch-like colour along scanlines near cursor Y
    row_hits: dict[int, list[tuple[int, int]]] = {}
    for y in range(max(0, int(cy) - 10), min(H, int(cy) + 12), 2):
        runs = []
        rs = None
        for x in range(x0, x1, 2):
            if is_swatch_col(*px[x, y][:3]):
                if rs is None:
                    rs = x
            else:
                if rs is not None and 10 <= (x - rs) <= 90:
                    runs.append((rs, x - 2))
                rs = None
        if runs:
            row_hits[y] = runs

    # Pick scanline with the most runs (≥5 squares in a row = palette row)
    best_y = None
    best_runs: list[tuple[int, int]] = []
    for y, runs in sorted(row_hits.items(), key=lambda kv: -len(kv[1])):
        # Check even spacing: gaps between consecutive runs should be small & regular
        if len(runs) < 5:
            continue
        gaps = [runs[i + 1][0] - runs[i][1] for i in range(len(runs) - 1)]
        widths = [r[1] - r[0] for r in runs]
        med_w = sorted(widths)[len(widths) // 2]
        if 2 <= sorted(gaps)[len(gaps) // 2] <= med_w * 0.6:
            best_y, best_runs = y, runs
            break
    if best_y is None:
        return []
    # Extend left/right on the same scanline to catch end swatches outside cursor window
    y_scan = best_y
    # Measure top & bottom of swatch row by scanning down/up at first swatch centre
    x_probe = (best_runs[0][0] + best_runs[0][1]) // 2
    y_top = y_scan
    while y_top > 0 and is_swatch_col(*px[x_probe, y_top - 1][:3]):
        y_top -= 1
    y_bot = y_scan
    while y_bot < H - 1 and is_swatch_col(*px[x_probe, y_bot + 1][:3]):
        y_bot += 1
    y_mid = (y_top + y_bot) / 2.0

    # Re-scan whole horizontal band across full width for evenly-spaced squares aligned to best_runs
    pitch = best_runs[1][0] - best_runs[0][0] if len(best_runs) > 1 else 26
    # Snap pitch from median spacing across all adjacent pairs
    pitches = [best_runs[i + 1][0] - best_runs[i][0] for i in range(len(best_runs) - 1)]
    pitches = [p for p in pitches if pitch * 0.6 <= p <= pitch * 1.5]
    if pitches:
        pitch = sorted(pitches)[len(pitches) // 2]

    # Walk left from best_runs[0] and right from best_runs[-1] with regular pitch
    starts = [r[0] for r in best_runs]
    left_x = best_runs[0][0] - pitch
    while left_x > 4:
        xm = int(left_x + (best_runs[0][1] - best_runs[0][0]) / 2)
        if xm < 0 or xm >= W or not is_swatch_col(*px[xm, int(y_mid)][:3]):
            break
        # verify spacing & square height
        starts.insert(0, int(left_x))
        left_x -= pitch
    right_x = best_runs[-1][1] + (sorted(gaps)[len(gaps) // 2] if gaps else 8)
    step_right = best_runs[-1][1] - best_runs[-1][0] + max(4, pitch - (best_runs[0][1] - best_runs[0][0]))
    # simpler: extend by pitch from last start
    last_start = starts[-1]
    while True:
        cand_s = int(round(last_start + pitch))
        xm = int(cand_s + (best_runs[0][1] - best_runs[0][0]) / 2)
        if xm >= W - 2 or not is_swatch_col(*px[xm, int(y_mid)][:3]):
            break
        starts.append(cand_s)
        last_start = cand_s
        if len(starts) > 20:
            break

    out = []
    w_est = (best_runs[0][1] - best_runs[0][0])
    for s in starts:
        cxs = s + w_est / 2.0
        if 0 <= int(cxs) < W:
            out.append((cxs, y_mid, _patch_rgb(im, cxs, y_mid, rad=3)))
    return out


def crosshair_colour_feedback(jpeg_bytes: str | bytes, cursor_px: tuple[int, int] | None,
                              frame_w: int, frame_h: int, task_text: str,
                              space: str = "norm1000",
                              elements_text: str = "") -> str | None:
    """Build a compact pixel-verified colour grounding line for feedback.

    Only runs when task mentions colour/fill or cursor is already sitting on a
    saturated swatch, so normal non-colour tasks are untouched.
    """
    target = _target_predicate(task_text)
    if target is None or cursor_px is None:
        return None
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    except Exception:
        return None
    if im.size != (frame_w, frame_h):
        im = im.resize((frame_w, frame_h))

    def fmt_pt(px, py):
        if space == "norm1000":
            return f"({round(px * 1000.0 / max(1, frame_w))}, {round(py * 1000.0 / max(1, frame_h))})"
        return f"({int(round(px))}, {int(round(py))})"

    cx, cy = cursor_px
    under_rgb = _patch_rgb(im, cx, cy, rad=3)
    ukey, uzh = classify_colour(under_rgb)
    label_en, label_zh, pred = target

    # Signal A: Windows hover tooltip text (e.g. `text "橙色" @746,454`) near cursor —
    # zero-ambiguity proof of which swatch the mouse is actually hovering over.
    tooltip_zh = None
    if elements_text and cursor_px is not None:
        import re as _re
        c_gx = round(cx * 1000.0 / max(1, frame_w)) if space == "norm1000" else int(round(cx))
        c_gy = round(cy * 1000.0 / max(1, frame_h)) if space == "norm1000" else int(round(cy))
        for m in _re.finditer(r'text\s+"([^"\n]{1,12})"\s+@(-?\d+),(-?\d+)', elements_text):
            label, ex, ey = m.group(1), int(m.group(2)), int(m.group(3))
            if _re.fullmatch(r"(深红|暗红|红色|亮红|橙色|橘色|黄色|绿色|蓝色|紫色|黑色|白色|灰色|标准色)", label):
                if abs(ex - c_gx) <= 45 and 0 <= (ey - c_gy) <= 80:
                    tooltip_zh = label
                    break

    # Only search the region near cursor (±160 grid X, ±120 grid Y) so we don't
    # accidentally pick the blue/red theme bars or slide objects far away when a
    # palette is open; but if no swatch is near cursor, fall back to full screen.
    def to_box():
        if space == "norm1000":
            x0 = max(0, int((cx - 160 / 1000.0 * frame_w)))
            y0 = max(0, int((cy - 120 / 1000.0 * frame_h)))
            x1 = min(frame_w, int(cx + 160 / 1000.0 * frame_w))
            y1 = min(frame_h, int(cy + 120 / 1000.0 * frame_h))
        else:
            x0, y0 = max(0, int(cx - 220)), max(0, int(cy - 140))
            x1, y1 = min(frame_w, int(cx + 220)), min(frame_h, int(cy + 140))
        return (x0, y0, x1, y1)

    bx0, by0, bx1, by1 = to_box()
    sub = im.crop((bx0, by0, bx1, by1))
    # Office standard-colour row geometry (10 evenly spaced squares):
    # 0:深红 1:标准亮红 2:橙 3:黄 4:浅绿 5:绿 6:蓝 7:深蓝 8:黑 9:紫 (order can vary slightly;
    # always verify chosen square's pixel RGB is red-ish, not orange).
    srow = _find_swatch_row_near_cursor(im, cx, cy, frame_w, frame_h, space)
    geom_swatches = []
    if len(srow) >= 6:
        idx_map = None
        if label_zh.startswith("亮纯红"):
            # standard bright red is index 1 (2nd square); dark red index 0
            if len(srow) >= 2:
                sx, sy, srgb = srow[1]
                # sanity: it should be red-family (R high, G low, B low)
                if srgb[0] >= 140 and srgb[1] <= 85 and srgb[2] <= 85:
                    geom_swatches = [(sx, sy, 500)]
        elif label_zh.startswith("深红") and len(srow) >= 1:
            sx, sy, srgb = srow[0]
            geom_swatches = [(sx, sy, 500)]
        elif label_zh.startswith("橙") and len(srow) >= 3:
            sx, sy, srgb = srow[2]
            if classify_colour(srgb)[0] == "orange":
                geom_swatches = [(sx, sy, 500)]
        elif label_zh.startswith("黄") and len(srow) >= 4:
            sx, sy, srgb = srow[3]
            if classify_colour(srgb)[0] == "yellow":
                geom_swatches = [(sx, sy, 500)]

    cands_local = _find_swatches(sub, pred)
    cands = geom_swatches if geom_swatches else [(x + bx0, y + by0, a) for x, y, a in cands_local]
    if not cands:
        cands = _find_swatches(im, pred)
        cands.sort(key=lambda c: (c[0] - cx) ** 2 + (c[1] - cy) ** 2)
    elif not geom_swatches:
        # Prefer swatches in the same horizontal palette row (dy within ~20 grid units)
        row_tol = 20.0 / 1000.0 * frame_h if space == "norm1000" else 22.0
        row_cands = [c for c in cands if abs(c[1] - cy) <= row_tol]
        if row_cands:
            cands = row_cands
        cands.sort(key=lambda c: (round(abs(c[1] - cy) / 25.0), (c[0] - cx) ** 2 + (c[1] - cy) ** 2))

    bits = [f"pixel under cyan crosshair = {uzh} ({ukey}) RGB{under_rgb}"]
    if tooltip_zh:
        bits.append(f'SYSTEM HOVER TOOLTIP near cursor reads "{tooltip_zh}" — PROOF the mouse is currently hovering on the {tooltip_zh} swatch, NOT {label_zh}!')
    if cands:
        shown = []
        for sx, sy, _ in cands[:2]:
            pos = fmt_pt(sx, sy)
            dx_g = (sx - cx) * (1000.0 / max(1, frame_w)) if space == "norm1000" else (sx - cx)
            dy_g = (sy - cy) * (1000.0 / max(1, frame_h)) if space == "norm1000" else (sy - cy)
            if abs(dx_g) < 3 and abs(dy_g) < 3:
                shown.append(f"{pos} [EXACT crosshair position]")
            else:
                unit = "grid" if space == "norm1000" else "px"
                shown.append(f"{pos} [offset dx={dx_g:+.0f}, dy={dy_g:+.0f} {unit} from crosshair]")
        bits.append(f"EXACT target {label_zh} ({label_en}) swatch centre(s) from pixel scan: " + ", ".join(shown))
    else:
        bits.append(f"no solid {label_zh} swatch found near crosshair — check visually before clicking")
    return "PIXEL COLOUR CHECK (exact local RGB read by code, trust this over eyeballing): " + "; ".join(bits) + "."

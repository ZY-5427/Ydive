"""Universal colour-swatch grounding & magnet-click assist (pure PIL + stdlib).

Works across ALL Windows apps (Office, WPS, Paint, Figma/Canva/web colour pickers,
system settings, etc.) — no app-specific element ids or fixed swatch positions.

Capabilities:
  1. Universal target-colour parsing: extracts the requested target colour from
     natural instructions that also mention the object's CURRENT colour
     (e.g. "把红色的正方形改回蓝色" -> target = blue; "把蓝色圆换成橙色" -> orange).
  2. Universal swatch-row grid detection: finds rows of >= 5 evenly-spaced solid
     colour squares anywhere on screen, regardless of palette theme or window size.
  3. HSV-hue-based colour classification (robust to display colour cast / warm night mode).
  4. Magnet-click snapping: when a colour palette is visible and the user clicks near
     the target colour swatch, snaps click coordinates to the exact swatch centre pixel.
     Never snaps clicks that land far away on canvas or unrelated UI.
"""

from __future__ import annotations

import colorsys
import io
import re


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
    """Classify RGB into (english_key, chinese_label) using HSV hue, saturation, value."""
    r8, g8, b8 = rgb
    mx = max(r8, g8, b8)
    mn = min(r8, g8, b8)
    val = mx / 255.0
    sat = 0.0 if mx == 0 else (mx - mn) / float(mx)
    h, s, v = colorsys.rgb_to_hsv(r8 / 255.0, g8 / 255.0, b8 / 255.0)
    h_deg = (h % 1.0) * 360.0

    if mx < 42:
        return ("black", "黑色")
    if sat < 0.14:
        if val > 0.88:
            return ("white", "白色")
        if val > 0.65:
            return ("light grey", "浅灰色")
        return ("grey", "灰色")

    # Hues (degrees):
    # red: <14 or >=345 | orange: 14..42 | yellow: 42..68 | green: 68..162
    # cyan: 162..196 | blue: 196..256 | purple: 256..330 | pink/red: >=330
    if h_deg < 14 or h_deg >= 345:
        if val >= 0.78 and sat >= 0.72:
            return ("bright red", "亮纯红(标准红)")
        return ("dark red", "暗红/深红")
    if h_deg < 42:
        return ("orange", "橙色")
    if h_deg < 68:
        return ("yellow", "黄色")
    if h_deg < 162:
        return ("green", "绿色")
    if h_deg < 196:
        return ("cyan", "青色")
    if h_deg < 256:
        # Blue family: distinguish standard blue vs dark navy vs light sky blue
        if val < 0.52:
            return ("dark blue", "深蓝色")
        if val >= 0.72 and sat < 0.58:
            return ("light blue", "浅蓝色")
        return ("blue", "蓝色")
    if h_deg < 330:
        return ("purple", "紫色")
    return ("pink", "粉红色")


# (canonical_key, chinese_label, predicate_fn_on_rgb, match_words)
_COLOUR_SPECS = [
    ("dark red", "深红/暗红",
     lambda rgb: classify_colour(rgb)[0] in ("dark red", "bright red") and rgb[0] > 85 and rgb[0] < 225 and rgb[1] < 60 and rgb[2] < 60,
     ("深红", "暗红", "酒红", "枣红", "砖红")),
    ("bright red", "亮纯红(标准红)",
     lambda rgb: classify_colour(rgb)[0] == "bright red" or (rgb[0] >= 185 and rgb[1] <= 75 and rgb[2] <= 75),
     ("标准红", "亮红", "鲜红", "正红", "大红", "纯红", "红")),
    ("orange", "橙色",
     lambda rgb: classify_colour(rgb)[0] == "orange",
     ("橙红", "橘红", "橙色", "橘色", "橘", "橙")),
    ("yellow", "黄色",
     lambda rgb: classify_colour(rgb)[0] == "yellow" and rgb[2] < 115,
     ("黄色", "金黄", "黄")),
    ("green", "绿色",
     lambda rgb: classify_colour(rgb)[0] == "green" and rgb[1] > 90,
     ("绿色", "草绿", "翠绿", "绿")),
    ("cyan", "青色",
     lambda rgb: classify_colour(rgb)[0] == "cyan" and rgb[2] > 110 and rgb[1] > 120,
     ("青色", "青绿", "青")),
    ("blue", "蓝色",
     lambda rgb: (lambda k, r, g, b: (k == "blue" and b >= 105 and b > r * 1.8 and b > g * 1.25) or (k == "dark blue" and b >= 95 and r < 45 and b > g * 1.7))(*((lambda c: (c, rgb[0], rgb[1], rgb[2]))(classify_colour(rgb)[0]))),
     ("标准蓝", "纯蓝", "蓝色", "蓝")),
    ("dark blue", "深蓝色",
     lambda rgb: (lambda c: c == "dark blue")(classify_colour(rgb)[0]) and rgb[2] >= 55 and rgb[0] < 50 and rgb[2] > rgb[0] * 2.2,
     ("深蓝", "藏蓝", "海军蓝", "深靛")),
    ("light blue", "浅蓝/天蓝色",
     lambda rgb: classify_colour(rgb)[0] in ("light blue", "cyan") and rgb[2] >= 150 and rgb[1] >= 130,
     ("浅蓝", "天蓝", "淡蓝", "湖蓝", "冰蓝")),
    ("purple", "紫色",
     lambda rgb: classify_colour(rgb)[0] == "purple" and rgb[2] > rgb[1] * 1.4,
     ("蓝紫", "紫罗兰", "紫色", "紫")),
    ("pink", "粉色",
     lambda rgb: classify_colour(rgb)[0] == "pink" and rgb[0] > 180 and rgb[1] > 80,
     ("粉红", "粉色", "浅粉", "粉")),
    ("black", "黑色",
     lambda rgb: max(rgb) <= 42,
     ("黑色", "纯黑", "黑")),
    ("white", "白色",
     lambda rgb: min(rgb) >= 225,
     ("白色", "纯白", "白")),
    ("grey", "灰色",
     lambda rgb: classify_colour(rgb)[0] in ("grey", "light grey"),
     ("灰色", "浅灰", "深灰", "灰")),
]


def _extract_target_colour_text(text: str) -> str:
    """Extract phrase naming the TARGET colour from the latest user instruction."""
    t = str(text or "")
    if "【用户指令】" in t:
        t = t.rsplit("【用户指令】", 1)[-1]
    # Strip our own appended hint blocks to avoid matching rule text colours!
    t = re.split(r"【(?:鼠标视觉操控|十字锚点|自我检查|标准色|色卡磁吸|色卡打开|切窗口|简单操作|看屏幕|自然回应|极速)", t)[0]
    # 1) Explicit change-verb segments (last one = final user intent)
    col_pat = (
        r"深红|暗红|酒红|枣红|标准红|亮红|鲜红|正红|大红|纯红|橙红|橘红|金黄|草绿|翠绿|青绿|"
        r"蓝紫|紫罗兰|深蓝|藏蓝|海军蓝|标准蓝|纯蓝|浅蓝|天蓝|淡蓝|湖蓝|冰蓝|粉红|浅粉|纯黑|纯白|浅灰|深灰|"
        r"红色|橙色|橘色|黄色|绿色|青色|蓝色|紫色|粉色|黑色|白色|灰色|红|橙|橘|黄|绿|青|蓝|紫|粉|黑|白|灰"
    )
    # Capture FULL matched colour phrase INCLUDING modifier (group 0), not inner group
    segs = re.findall(
        r"(?:改回|改成|改为|变成|变为|换为|换成|设为|设置为|填充为|填充成|填充|调整成|调成|染成|选成|选回)"
        r"\s*(?:标准色|" + col_pat + r")",
        t,
    )
    if segs and segs[-1].endswith("标准色"):
        segs = segs[:-1] + [segs[-1].replace("标准色", "标准红")]
    if segs:
        return segs[-1]
    # 2) Strip '[colour]的?[object]' phrases so existing-object colour is ignored
    noun_pat = r"(?:正方形|方形|矩形|圆形|椭圆|方块|形状|色块|圆|方|图标|字体|文字|文本|背景|卡片|开关|按钮|线条|边框|轮廓|填充|区域|图形|画框|框|球)"
    t2 = re.sub(col_pat + r"(?:色)?\s*的?\s*" + noun_pat, "", t)
    # 3) Also prefer segment after 颜色/填充/底色
    m_fill = re.findall(r"(?:填充色|填充|颜色|底色|色调)\s*(?:是|为|成)?\s*(?:(?:标准|纯|亮|深|暗|浅|淡)" + col_pat + r"|" + col_pat + r")", t2)
    if m_fill:
        return m_fill[-1]
    return t2 or t


def _target_predicate(text: str):
    """Return (canonical_key, chinese_label, predicate_fn) or None if no colour target."""
    t = _extract_target_colour_text(text)
    # Check multi-char / specific phrases first so e.g. 深蓝 wins over 蓝, 标准红/深红 over 红.
    ordered = sorted(_COLOUR_SPECS, key=lambda spec: -max(len(w) for w in spec[3]))
    for key, zh, pred, words in ordered:
        # Longer/more specific match words win: check if ANY specific word of this spec is in t,
        # and prefer the longest matching keyword across all specs.
        pass
    # Collect (match_word_len, specificity_rank, spec) matches
    hits = []
    for rank, (key, zh, pred, words) in enumerate(ordered):
        for w in words:
            if w in t:
                hits.append((len(w), rank, (key, zh, pred)))
    if not hits:
        return None
    # Longest keyword wins (e.g. 深蓝 len=2 beats 蓝 len=1; 标准蓝 len=3 beats 蓝); tie-break earlier rank
    hits.sort(key=lambda h: (-h[0], h[1]))
    return hits[0][2]


def detect_palette_row_grid(im) -> list[tuple]:
    """Find horizontal rows of >= 5 evenly-spaced solid colour squares on screen
    (handles white/light swatches by contrast against local background)."""
    W, H = im.size
    px = im.load()

    def bg_luma(x, y):
        # Sample above/below the row (outside swatch band) so neighbours' colours never pollute bg
        vals = []
        for dy in (-16, 16, -22, 22):
            yy = max(0, min(H - 1, int(y) + dy))
            for dx in (-12, 0, 12):
                xx = max(0, min(W - 1, int(x) + dx))
                r, g, b = px[xx, yy][:3]
                vals.append((r + g + b) // 3)
        vals.sort()
        return vals[len(vals) // 2]  # median

    def is_sq(r, g, b, bg):
        mx, mn = max(r, g, b), min(r, g, b)
        luma = (r + g + b) / 3.0
        if mx > 45 and (mx - mn) > 42:
            return True
        if mx < 35:
            return True
        if abs(luma - bg) >= 45 and (mx - mn) < 22:
            return True
        return False

    step = 3
    candidates = []
    for y in range(10, H - 10, step):
        bg = bg_luma(W // 2, y)
        runs = []
        s = None
        for x in range(8, W - 8, step):
            if is_sq(*px[x, y][:3], bg):
                if s is None:
                    s = x
            else:
                if s is not None and 9 <= (x - s) <= 75:
                    runs.append((s, x))
                s = None
        if len(runs) < 5:
            continue
        widths = [r[1] - r[0] for r in runs]
        med_w = sorted(widths)[len(widths) // 2]
        seqs = []
        cur = [runs[0]]
        for r in runs[1:]:
            pitch = r[0] - cur[-1][0]
            gap = r[0] - cur[-1][1]
            if gap < med_w * 0.9 and med_w * 1.05 <= pitch <= med_w * 2.5:
                cur.append(r)
            else:
                if len(cur) >= 5:
                    seqs.append(cur)
                cur = [r]
        if len(cur) >= 5:
            seqs.append(cur)
        for sq in seqs:
            candidates.append((y, sq, med_w))

    candidates.sort(key=lambda t: (-len(t[1]), t[0]))
    kept_raw = []
    for y, sq, med_w in candidates:
        if all(abs(y - item[0]) > 28 for item in kept_raw):
            x_p = (sq[0][0] + sq[0][1]) // 2

            def sq_at(yy):
                r, g, b = px[x_p, yy][:3]
                mx, mn = max(r, g, b), min(r, g, b)
                return (mx > 45 and mx - mn > 35) or mx < 35

            y_top = y
            while y_top > 0 and sq_at(y_top - 1):
                y_top -= 1
            y_bot = y
            while y_bot < H - 1 and sq_at(y_bot + 1):
                y_bot += 1
            h_box = y_bot - y_top
            if h_box < 8:
                continue
            yc = (y_top + y_bot) / 2.0
            w_avg = sum(r[1] - r[0] for r in sq) / len(sq)
            row_items = [((a[0] + a[1]) / 2.0, yc, _patch_rgb(im, (a[0] + a[1]) / 2.0, yc, rad=2)) for a in sq]
            pitches = [sq[k + 1][0] - sq[k][0] for k in range(len(sq) - 1)]
            pitch_med = sorted(pitches)[len(pitches) // 2]
            kept_raw.append((y, sq, row_items, pitch_med, w_avg))

    final_rows = []
    for item in kept_raw:
        yc = item[2][0][1]
        if all(abs(yc - fr[2][0][1]) > 15 for fr in final_rows):
            final_rows.append(item)
    final_rows.sort(key=lambda t: t[2][0][1])
    return final_rows


def _pick_target_row(grid_rows, label_en: str, pred):
    """Choose the palette row to draw target swatch from:
    - If multiple stacked rows (theme row above standard/default colour row), pick a row
      that contains a rich colour span (red AND orange/yellow/green/blue variety), preferring
      the bottom-most such row; fall back to bottom-most valid row of >= 5 squares.
    - Works for single-row swatch strips too.
    """
    if not grid_rows:
        return None
    valid = [g for g in grid_rows if len(g[2]) >= 5]
    if not valid:
        return None

    def variety_score(row_tup):
        keys = {classify_colour(it[2])[0] for it in row_tup[2]}
        return len(keys)

    # Prefer rows with high colour variety (not monochrome black/grey/white rows) — bottom-most among them
    colourful = [g for g in valid if variety_score(g) >= 4]
    chosen = colourful[-1] if colourful else valid[-1]
    return (chosen[2], chosen[3], chosen[4], chosen[2][0][1])


def _match_pred(label_en: str, pred, srgb):
    try:
        return bool(pred(srgb))
    except Exception:
        return False


def _target_swatch_from_grid(grid_rows, target):
    """Return (sx, sy, srgb, pitch, row_bbox_info) for the best matching swatch in palette, or None."""
    if not target or not grid_rows:
        return None
    label_en, label_zh, pred = target
    sel = _pick_target_row(grid_rows, label_en, pred)
    if sel is None:
        return None
    items, pitch, w_avg, yc = sel
    cands = [(it[0], it[1], it[2]) for it in items if _match_pred(label_en, pred, it[2])]
    if not cands:
        # Fallback: search other colourful rows if bottom row didn't have that colour
        for g in reversed(grid_rows):
            if g is sel:
                continue
            for it in g[2]:
                if _match_pred(label_en, pred, it[2]):
                    cands = [(it[0], it[1], it[2])]
                    break
            if cands:
                pitch = g[3]
                yc = it[1]
                items = g[2]
                break
    if not cands:
        return None
    # If multiple swatches match (e.g. theme blue and standard blue both match), prefer the one in
    # the chosen standard row closest to other matches (already in items of selected row when found).
    best = min(cands, key=lambda c: abs(c[0] - items[len(items) // 2][0]))  # default deterministic
    # Prefer leftmost? No, swatches are distinct colours — take the first matching in row order
    # but ensure saturated cleanest swatch (max saturation among matches for vivid colours)
    if label_en in ("blue", "bright red", "yellow", "green", "orange", "purple"):
        best = max(cands, key=lambda c: (max(c[2]) - min(c[2])))
    else:
        best = cands[0]

    xs_all = [it[0] for g in grid_rows for it in g[2]]
    ys_all = [it[1] for g in grid_rows for it in g[2]]
    w_all = max(g[4] for g in grid_rows)
    bbox = (min(xs_all) - w_all / 2.0, min(ys_all) - w_all / 2.0,
            max(xs_all) + w_all / 2.0, max(ys_all) + w_all / 2.0)
    return (best[0], best[1], best[2], pitch, bbox)


def snap_click_to_target_swatch(jpeg_bytes: bytes, click_px: tuple[float, float],
                                frame_w: int, frame_h: int, task_text: str,
                                space: str = "norm1000", elements_text: str = ""):
    """Magnet-snap a click inside a colour palette to the exact centre of the target
    colour swatch. Universal across any app's palette; never snaps canvas/UI clicks
    outside a detected palette area."""
    target = _target_predicate(task_text)
    if target is None:
        return None
    try:
        from PIL import Image
        im = Image.open(io.BytesIO(jpeg_bytes)).convert("RGB")
    except Exception:
        return None
    if im.size != (frame_w, frame_h):
        im = im.resize((frame_w, frame_h))
    cx, cy = click_px

    grid_rows = detect_palette_row_grid(im)
    info = _target_swatch_from_grid(grid_rows, target)
    if info is None:
        return None
    sx, sy, srgb, pitch, bbox = info
    label_zh = target[1]
    x_left, y_top, x_right, y_bot = bbox
    in_panel = (x_left - pitch * 1.1 <= cx <= x_right + pitch * 1.1) and (y_top - pitch * 1.1 <= cy <= y_bot + pitch * 1.1)
    dist = ((sx - cx) ** 2 + (sy - cy) ** 2) ** 0.5
    near_target = dist <= max(20.0, pitch * 1.2)
    # Hard cap: never teleport clicks across huge screen distances (>130 screenshot px)
    if (in_panel or near_target) and dist <= 130.0:
        rgb_t = tuple(int(v) for v in srgb)
        return (sx, sy, f"magnet-snapped from ({int(round(cx))},{int(round(cy))}) to {label_zh} swatch centre RGB{rgb_t} (dist {dist:.1f}px)")
    return None


def crosshair_colour_feedback(jpeg_bytes: bytes, cursor_px: tuple[int, int] | None,
                              frame_w: int, frame_h: int, task_text: str,
                              space: str = "norm1000", elements_text: str = "") -> str | None:
    """Tell model the exact swatch position matching target colour (same geometry as magnet snap)."""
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
    grid_rows = detect_palette_row_grid(im)
    info = _target_swatch_from_grid(grid_rows, target)

    # Tooltip near cursor (hover label like "蓝色" or "橙色")
    tooltip_zh = None
    if elements_text:
        c_gx = cx * 1000.0 / max(1, frame_w) if space == "norm1000" else cx
        c_gy = cy * 1000.0 / max(1, frame_h) if space == "norm1000" else cy
        for m in re.finditer(r'text\s+"([^"\n]{1,12})"\s+@(-?\d+),(-?\d+)', elements_text):
            lbl, ex, ey = m.group(1), int(m.group(2)), int(m.group(3))
            if re.fullmatch(r"(深红|暗红|红色|亮红|橙色|橘色|黄色|绿色|蓝色|紫色|黑色|白色|灰色|标准色)", lbl):
                if abs(ex - c_gx) <= 45 and 0 <= (ey - c_gy) <= 80:
                    tooltip_zh = lbl
                    break

    if info is None:
        if tooltip_zh:
            return f'COLOUR CHECK: mouse hover tooltip says "{tooltip_zh}". Target colour = {target[1]}.'
        return None

    sx, sy, srgb, pitch, bbox = info
    pos = fmt_pt(sx, sy)
    srgb_t = tuple(int(v) for v in srgb)
    dx_g = (sx - cx) * (1000.0 / max(1, frame_w)) if space == "norm1000" else (sx - cx)
    dy_g = (sy - cy) * (1000.0 / max(1, frame_h)) if space == "norm1000" else (sy - cy)
    unit = "0-1000 grid" if space == "norm1000" else "px"
    s = (f"COLOUR SWATCH LOCATOR: user wants {target[1]} — matching colour swatch on screen is at "
         f"FULL-SCREEN {pos} (RGB{srgb_t}); offset from current cursor = dx={dx_g:+.0f}, dy={dy_g:+.0f} {unit}. "
         f"MAGNET ASSIST ACTIVE: click near {pos} inside the colour palette and the system will automatically snap your click "
         f"to the exact centre of this {target[1]} swatch.")
    if tooltip_zh:
        s += f' (Current hover tooltip: "{tooltip_zh}".)'
    return s

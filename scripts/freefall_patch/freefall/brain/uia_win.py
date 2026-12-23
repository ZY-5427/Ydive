"""Windows UI Automation elements for the planner (local voice-kit patch).

Once per planner turn, read the foreground window's UI Automation tree (plus
the taskbar/tray) in cached COM calls and give the model numbered lines:

    #1 tab "插入" @435,52
    #98 button "微信" @867,978

Names are exact control names (Name, else HelpText tooltip), and @x,y is the
control's centre in the same 0-1000 grid the screenshot uses.  Since v12 the
same scan is handed to the planner as an `elements.ElementTable`
(`element_table()`), so it can also act by id — `press #N`, `click #N`,
`type #N "text"`, `focus #N` — and `resolve_live()` re-reads the control just
before clicking its exact centre (refusing stale targets).  Popup menus are
listed first and marked `(in open menu)`/`(in open popover)` so a control on
top wins over a same-named one behind it.  Idea adapted from OpenUltron's
Pilot (MIT), StarDive's element table and Freefall's own accessibility
element table.

Only standard, named, actionable controls on the captured display are listed.
Plain text controls are listed (role "text") only to read state/results, never
to click.  Never raises: any UIA failure simply yields an empty list / None.
"""

from __future__ import annotations

import ctypes
import os
import pathlib
import sys
from ctypes import wintypes

MAX_ACTIONABLE = 120  # foreground window controls
MAX_TASKBAR = 35  # taskbar + tray + open overflow
MAX_POPUP = 60  # visible menus / drop-downs / floating palettes of the front app
MAX_TEXT = 10
MAX_NODES = 600
MAX_NAME = 60

# UIA_*ControlTypeId -> role word used in the prompt lines.
_ACTION_ROLES = {
    50000: "button",
    50002: "checkbox",
    50003: "combo",
    50004: "field",
    50005: "link",
    50007: "listitem",
    50011: "menuitem",
    50013: "radio",
    50015: "slider",
    50016: "spinner",
    50019: "tab",
    50024: "treeitem",
    50029: "dataitem",
    50031: "splitbutton",
    50035: "header",
}
_TEXT_TYPE = 50020

# Name, ControlType, BoundingRectangle, IsOffscreen, IsPassword,
# LocalizedControlType, HelpText, IsEnabled
_PROPS = (30005, 30003, 30001, 30022, 30019, 30004, 30013, 30010)

# Our own HUD / other Tk helper windows must not become the element source.
_SKIP_CLASSES = {"TkTopLevel", "TkChild"}
_TASKBAR_CLASSES = {"Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
_OVERFLOW_CLASSES = {"TopLevelWindowForOverflowXamlIsland", "NotifyIconOverflowWindow"}
# Never collect these as popups: tooltips/IME/COM helper windows are not menus.
_NOISE_CLASSES = {
    "tooltips_class32",
    "IME",
    "MSCTFIME UI",
    "OleDdeWndClass",
    "GDI+ Hook Window Class",
    "DDE Server Window",
}

_user32 = None
_dwmapi = None
if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = ctypes.c_long
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    _user32.IsWindowEnabled.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.EnumWindows.argtypes = [_ENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    try:
        _dwmapi = ctypes.WinDLL("dwmapi")
        _dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except Exception:
        _dwmapi = None


def _ensure_vendor() -> None:
    """Make the vendored uiautomation/comtypes importable by Freefall's own
    bundled Python (which runs with -I and has neither installed)."""
    vendor = pathlib.Path(__file__).resolve().parents[2] / "_vendor"
    if vendor.is_dir() and str(vendor) not in sys.path:
        sys.path.insert(0, str(vendor))


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = _user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value if n else ""


def _pid_of(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _ours(hwnd: int) -> bool:
    return _pid_of(hwnd) == os.getpid() or _class_name(hwnd) in _SKIP_CLASSES


def _foreground_window() -> int:
    """The window in front, skipping our own (e.g. the voice HUD)."""
    fg = _user32.GetForegroundWindow()
    if fg and not _ours(fg):
        return int(fg)
    found: list[int] = []

    @_ENUMPROC
    def each(hwnd: int, _lp: int) -> bool:  # top to bottom, in z-order
        if (
            _user32.IsWindowVisible(hwnd)
            and not _user32.IsIconic(hwnd)
            and _user32.GetWindowTextLengthW(hwnd)
            and not (_user32.GetWindowLongW(hwnd, -20) & 0x80)  # WS_EX_TOOLWINDOW
            and _class_name(hwnd) not in ("Progman", "Shell_TrayWnd")
            and not _ours(hwnd)
        ):
            found.append(int(hwnd))
            return False
        return True

    _user32.EnumWindows(each, 0)
    return found[0] if found else int(fg or 0)


def _taskbar_windows() -> list[int]:
    """Taskbar(s) + the visible tray overflow window (hidden icons, when ^ is open)."""
    out: list[int] = []

    @_ENUMPROC
    def each(hwnd: int, _lp: int) -> bool:
        cls = _class_name(hwnd)
        if cls in _TASKBAR_CLASSES and _user32.IsWindowVisible(hwnd):
            out.append(int(hwnd))
        elif cls in _OVERFLOW_CLASSES and _user32.IsWindowVisible(hwnd):
            out.append(int(hwnd))
        return True

    _user32.EnumWindows(each, 0)
    return out


def _cloaked(hwnd: int) -> bool:
    """True when DWM says the window is cloaked (hidden UWP ghost windows)."""
    if _dwmapi is None:
        return False
    try:
        val = wintypes.DWORD(0)
        res = _dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(val), ctypes.sizeof(val))
        return res == 0 and bool(val.value)
    except Exception:
        return False


def _popup_windows(fg: int) -> list[int]:
    """Visible popup windows of the front app: menus (#32768), combo drop-downs,
    tool palettes and owned dialogs. Excludes the main window itself and disabled
    parents behind a modal dialog so background controls never flood the list."""
    if not fg:
        return []
    pid = _pid_of(fg)
    out: list[tuple[int, int]] = []  # (area, hwnd), larger windows first

    @_ENUMPROC
    def each(hwnd: int, _lp: int) -> bool:
        if hwnd == fg or _pid_of(hwnd) != pid:
            return True
        if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd) or not _user32.IsWindowEnabled(hwnd):
            return True
        cls = _class_name(hwnd)
        if cls in _SKIP_CLASSES or cls in _TASKBAR_CLASSES or cls in _NOISE_CLASSES or _cloaked(hwnd):
            return True
        owner = _user32.GetWindow(hwnd, 4)  # GW_OWNER
        tool = bool(_user32.GetWindowLongW(hwnd, -20) & 0x80)  # WS_EX_TOOLWINDOW
        if not (owner or tool or cls in ("#32768", "ComboBox")):
            return True  # a normal unowned top-level window, not a popup
        rect = wintypes.RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w, h = rect.right - rect.left, rect.bottom - rect.top
        if w > 0 and h > 0 and w < 1200 and h < 1000:  # skip giant owner windows
            out.append((w * h, int(hwnd)))
        return True

    _user32.EnumWindows(each, 0)
    out.sort(reverse=True)
    return [h for _, h in out[:4]]


def _clean(name: str) -> str:
    return " ".join((name or "").split())[:MAX_NAME]


def _shot_rect(mapping, r):
    """UIA rect (global physical px) -> (x, y, w, h) in screenshot pixels, clamped."""
    left = max(r.left, mapping.origin_x)
    top = max(r.top, mapping.origin_y)
    right = min(r.right, mapping.origin_x + mapping.width_pt)
    bottom = min(r.bottom, mapping.origin_y + mapping.height_pt)
    if right <= left or bottom <= top:
        return None
    p1 = mapping.to_shot(left, top)
    p2 = mapping.to_shot(right - 0.001, bottom - 0.001)
    if p1 is None or p2 is None:
        return None
    return p1[0], p1[1], max(1, p2[0] - p1[0] + 1), max(1, p2[1] - p1[1] + 1)


def _collect(
    auto,
    U,
    hwnd: int,
    mapping,
    frame,
    space: str,
    quote,
    max_action: int,
    max_text: int,
    layer: str = "",
):
    """Walk one window's cached UIA tree.

    Returns (actionable, texts) as dicts: actionable items carry role, name,
    grid centre (gx, gy), area, frame-pixel rect, enabled and layer; texts
    carry name, gx, gy and rect. `layer` marks popup elements (menu/popover)."""
    actionable: list[dict] = []
    texts: list[dict] = []
    seen_text: set[str] = set()
    win = auto.ControlFromHandle(hwnd)
    if win is None:
        return actionable, texts
    box = win.BoundingRectangle
    if box.right <= box.left or box.bottom <= box.top:
        return actionable, texts
    iu = U._AutomationClient.instance().IUIAutomation
    req = iu.CreateCacheRequest()
    for prop in _PROPS:
        req.AddProperty(prop)
    req.TreeScope = 7  # element and all descendants
    req.TreeFilter = iu.CreateAndCondition(
        iu.RawViewCondition, iu.CreatePropertyCondition(30022, False)
    )
    try:
        root = win.Element.BuildUpdatedCache(req)
    except Exception:
        return actionable, texts
    stack = [root]
    nodes = 0
    while stack and nodes < MAX_NODES and (
        len(actionable) < max_action or len(texts) < max_text
    ):
        e = stack.pop()
        nodes += 1
        try:
            ct = e.CachedControlType
            r = e.CachedBoundingRectangle
            raw = e.CachedName or e.CachedHelpText or ""
            password = bool(e.CachedIsPassword)
            try:
                enabled = bool(e.CachedIsEnabled)
            except Exception:
                enabled = True
        except Exception:
            continue  # the control went away mid-read
        name = _clean(raw)
        if r.right > r.left and r.bottom > r.top and name:
            cx = (r.left + r.right) // 2
            cy = (r.top + r.bottom) // 2
            if box.left <= cx <= box.right and box.top <= cy <= box.bottom:
                rect = _shot_rect(mapping, r)
                if rect is not None:
                    sx, sy, sw, sh = rect
                    scx, scy = sx + sw // 2, sy + sh // 2
                    if space == "norm1000":
                        gx = round(scx * 1000 / max(1, frame.width))
                        gy = round(scy * 1000 / max(1, frame.height))
                    else:
                        gx, gy = scx, scy
                    role = _ACTION_ROLES.get(ct)
                    if role and not password and len(actionable) < max_action:
                        area = (r.right - r.left) * (r.bottom - r.top)
                        item = {
                            "role": role, "name": name, "gx": gx, "gy": gy, "area": area,
                            "rect": rect, "enabled": enabled, "layer": layer,
                        }
                        prev = actionable[-1] if actionable else None
                        if prev and (prev["role"], prev["name"]) == (role, name) and area > prev["area"]:
                            pass  # outer wrapper of a same-named control: keep the inner one
                        elif prev and (prev["role"], prev["name"]) == (role, name):
                            actionable[-1] = item
                        else:
                            actionable.append(item)
                    elif (
                        ct == _TEXT_TYPE
                        and len(texts) < max_text
                        and len(name) <= 100
                        and name not in seen_text
                    ):
                        seen_text.add(name)
                        texts.append({"name": name, "gx": gx, "gy": gy, "rect": rect})
        try:
            kids = e.GetCachedChildren()
        except Exception:
            kids = None
        if kids:
            for i in range(kids.Length - 1, -1, -1):
                try:
                    stack.append(kids.GetElement(i))
                except Exception:
                    pass
    return actionable, texts


def _table_elements(actionable, texts) -> dict[int, dict]:
    """Numbered ElementTable entries from the collected controls (1-based)."""
    out: dict[int, dict] = {}
    n = 0
    for a in actionable:
        n += 1
        rx, ry, rw, rh = a["rect"]
        el = {"role": a["role"], "title": a["name"], "x": rx, "y": ry, "w": rw, "h": rh}
        if a.get("enabled") is False:
            el["enabled"] = False
        if a.get("layer"):
            el["layer"] = a["layer"]
        out[n] = el
    for t in texts:
        if any(
            a["name"] == t["name"] and abs(a["gx"] - t["gx"]) <= 25 and abs(a["gy"] - t["gy"]) <= 25
            for a in actionable
        ):
            continue
        n += 1
        rx, ry, rw, rh = t["rect"]
        out[n] = {"role": "text", "title": t["name"], "x": rx, "y": ry, "w": rw, "h": rh}
    return out


def _scan(auto, U, mapping, frame, space, quote):
    """Collect popup layers first (menus/popovers sit on top), then the front
    window, then the taskbar/tray. Returns (actionable, texts)."""
    fg = _foreground_window()
    actionable: list[dict] = []
    texts: list[dict] = []
    seen_pos: set[tuple] = set()

    def take(hwnd: int, max_action: int, max_text: int, layer: str = "") -> int:
        before = len(actionable)
        try:
            act, txt = _collect(auto, U, hwnd, mapping, frame, space, quote, max_action, max_text, layer)
        except Exception:
            return 0
        for item in act:
            key = (item["role"], item["name"], item["gx"], item["gy"])
            if key not in seen_pos:
                seen_pos.add(key)
                actionable.append(item)
        texts.extend(txt)
        return len(actionable) - before

    if fg and not _ours(fg):
        pop_left = MAX_POPUP
        for hwnd in _popup_windows(fg):
            if pop_left <= 0:
                break
            layer = "menu" if _class_name(hwnd) in ("#32768", "ComboBox") else "popover"
            pop_left -= take(hwnd, pop_left, 0, layer)
        take(fg, MAX_ACTIONABLE, MAX_TEXT)
    for hwnd in _taskbar_windows():
        if hwnd != fg:
            take(hwnd, MAX_TASKBAR, 0)
    return actionable, texts


def _uia_setup():
    """Make this process DPI-aware and import the vendored UIA modules."""
    try:
        from .._win32 import ensure_dpi_aware

        ensure_dpi_aware()  # UIA rects and the frame share physical screen pixels
    except Exception:
        pass
    _ensure_vendor()
    import uiautomation as auto
    from uiautomation import uiautomation as U

    return auto, U


def element_table(frame, space: str = "norm1000"):
    """This turn's UIA controls as an elements.ElementTable, or None.

    Lines are the same `#N role "name" @x,y` the voice prompt always showed,
    but each element also carries its frame-pixel rect and enabled flag so the
    planner can act on an id (`press #N`, `type #N "..."`, `focus #N`) and the
    local executor can re-read the live control before clicking its centre.
    Popup menu/popover items come first and are marked with their layer."""
    if sys.platform != "win32":
        return None
    try:
        auto, U = _uia_setup()
        from ..act.mapping import Mapping
        from ..commands import quote
        from ..elements import ElementTable

        mapping = Mapping.for_frame(frame)
        with auto.UIAutomationInitializerInThread():
            actionable, texts = _scan(auto, U, mapping, frame, space, quote)
        els = _table_elements(actionable, texts)
        if not els:
            return None
        seq = int(getattr(frame, "seq", 0) or 0)
        return ElementTable(f"uia-{seq}", seq, frame.width, frame.height, els)
    except Exception:
        return None


def element_lines(frame, space: str = "norm1000") -> list[str]:
    """Prompt lines for popups + foreground window + taskbar/tray controls, or []."""
    table = element_table(frame, space)
    if table is None:
        return []
    try:
        return table.lines(space)
    except Exception:
        return []


class StaleTarget(Exception):
    """The control behind an element id is gone, disabled or no longer unique."""


def resolve_live(element: dict, frame) -> tuple[int, int]:
    """Re-read UIA now for `element` (an entry from this turn's table) and
    return its current centre in frame (screenshot) pixels.

    The table's id is only valid for the turn it was shown in, so the control
    is found again by role and name, preferring the one nearest to where the
    list showed it. Raises StaleTarget when it is gone, disabled, ambiguous
    or moved too far to be the same control, so the planner looks again
    instead of clicking stale coordinates."""
    if sys.platform != "win32":
        raise StaleTarget("element lookup needs Windows")
    try:
        auto, U = _uia_setup()
        from ..act.mapping import Mapping
        from ..commands import quote

        mapping = Mapping.for_frame(frame)
        want_role = str(element.get("role") or "")
        want_name = str(element.get("title") or "")
        ex = float(element.get("x", 0)) + float(element.get("w", 0)) / 2.0
        ey = float(element.get("y", 0)) + float(element.get("h", 0)) / 2.0
        found: list[dict] = []

        def scan(hwnd: int, max_action: int, max_text: int) -> None:
            try:
                act, txt = _collect(auto, U, hwnd, mapping, frame, "norm1000", quote, max_action, max_text)
            except Exception:
                return
            for a in act:
                if a["role"] == want_role and a["name"] == want_name:
                    found.append(a)
            if want_role == "text":
                for t in txt:
                    if t["name"] == want_name:
                        found.append(
                            {"role": "text", "name": t["name"], "gx": t["gx"], "gy": t["gy"],
                             "rect": t["rect"], "enabled": True}
                        )

        with auto.UIAutomationInitializerInThread():
            fg = _foreground_window()
            if fg and not _ours(fg):
                for hwnd in _popup_windows(fg):
                    scan(hwnd, MAX_POPUP, 0)
                scan(fg, MAX_ACTIONABLE, MAX_TEXT if want_role == "text" else 0)
            for hwnd in _taskbar_windows():
                if hwnd != fg:
                    scan(hwnd, MAX_TASKBAR, 0)
        if not found:
            raise StaleTarget(f'{want_role} "{want_name}" is no longer on screen')

        def dist(a: dict) -> float:
            r = a["rect"]
            return ((r[0] + r[2] / 2.0 - ex) ** 2 + (r[1] + r[3] / 2.0 - ey) ** 2) ** 0.5

        found.sort(key=dist)
        # The same control can be exposed in more than one UIA tree (e.g.
        # Edge's bookmark popover shows its menu items both in the owned popup
        # window and in the main window's tree). Collapse matches whose centres
        # sit on the same spot before calling it ambiguous.
        unique: list[dict] = []
        for a in found:
            ra = a["rect"]
            ax = ra[0] + ra[2] / 2.0
            ay = ra[1] + ra[3] / 2.0
            if any(
                abs(ax - (b["rect"][0] + b["rect"][2] / 2.0)) <= 10.0
                and abs(ay - (b["rect"][1] + b["rect"][3] / 2.0)) <= 10.0
                for b in unique
            ):
                continue
            unique.append(a)
        best = unique[0]
        if len(unique) > 1 and dist(unique[1]) < 12.0:
            raise StaleTarget(f'{want_role} "{want_name}" now matches more than one control')
        if dist(best) > max(140.0, 0.12 * float(getattr(frame, "width", 1280) or 1280)):
            raise StaleTarget(f'{want_role} "{want_name}" moved too far from where the list showed it')
        if best.get("enabled") is False:
            raise StaleTarget(f'{want_role} "{want_name}" is disabled now')
        r = best["rect"]
        return int(round(r[0] + r[2] / 2.0)), int(round(r[1] + r[3] / 2.0))
    except StaleTarget:
        raise
    except Exception as exc:
        raise StaleTarget(f"element lookup failed: {exc}")

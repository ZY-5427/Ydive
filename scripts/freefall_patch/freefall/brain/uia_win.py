"""Windows UI Automation elements for the planner (local voice-kit patch).

Once per planner turn, read the foreground window's UI Automation tree (plus
the taskbar/tray) in cached COM calls and give the model numbered lines:

    #1 tab "插入" @435,52
    #98 button "微信" @867,978

Names are exact control names (Name, else HelpText tooltip), and @x,y is the
control's centre in the same 0-1000 grid the screenshot uses, so `click 435 52`
lands on the very centre of the named tab/button/icon instead of the model
eyeballing labels or tray icons ("插入" clicked as "开始"/"绘图", 微信 clicked as
Wi-Fi).  Idea adapted from OpenUltron's Pilot (MIT) and Freefall's own
accessibility element table.

Only standard, named, actionable controls on the captured display are listed.
Plain text controls are listed (role "text") only to read state/results, never
to click.  Never raises: any UIA failure simply yields an empty list.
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
# LocalizedControlType, HelpText
_PROPS = (30005, 30003, 30001, 30022, 30019, 30004, 30013)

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
):
    """Walk one window's cached UIA tree. Returns (actionable, texts)."""
    actionable: list[tuple[str, str, int, int, int]] = []
    texts: list[tuple[str, int, int]] = []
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
        except Exception:
            continue  # the control went away mid-read
        name = _clean(raw)
        if r.right > r.left and r.bottom > r.top and name:
            cx = (r.left + r.right) // 2
            cy = (r.top + r.bottom) // 2
            if box.left <= cx <= box.right and box.top <= cy <= box.bottom:
                shot = mapping.to_shot(cx, cy)
                if shot is not None:
                    if space == "norm1000":
                        gx = round(shot[0] * 1000 / max(1, frame.width))
                        gy = round(shot[1] * 1000 / max(1, frame.height))
                    else:
                        gx, gy = shot
                    role = _ACTION_ROLES.get(ct)
                    if role and not password and len(actionable) < max_action:
                        area = (r.right - r.left) * (r.bottom - r.top)
                        key = (role, name)
                        if (
                            actionable
                            and (actionable[-1][0], actionable[-1][1]) == key
                            and area > actionable[-1][4]
                        ):
                            pass  # outer wrapper of a same-named control: keep the inner one
                        elif actionable and (actionable[-1][0], actionable[-1][1]) == key:
                            actionable[-1] = (role, name, gx, gy, area)
                        else:
                            actionable.append((role, name, gx, gy, area))
                    elif (
                        ct == _TEXT_TYPE
                        and len(texts) < max_text
                        and len(name) <= 100
                        and name not in seen_text
                    ):
                        seen_text.add(name)
                        texts.append((name, gx, gy))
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


def _pack(actionable, texts, quote) -> list[str]:
    """Number and format the combined lists; drop text copies of listed controls."""
    actionable, texts = list(actionable), list(texts)
    out: list[str] = []
    n = 0
    for role, name, gx, gy, _area in actionable:
        n += 1
        out.append(f"#{n} {role} {quote(name)} @{gx},{gy}")
    for name, gx, gy in texts:
        if any(
            a[1] == name and abs(a[2] - gx) <= 25 and abs(a[3] - gy) <= 25
            for a in actionable
        ):
            continue
        n += 1
        out.append(f"#{n} text {quote(name)} @{gx},{gy}")
    return out


def element_lines(frame, space: str = "norm1000") -> list[str]:
    """Prompt lines for the foreground window + taskbar/tray controls, or []."""
    if sys.platform != "win32":
        return []
    try:
        from .._win32 import ensure_dpi_aware

        ensure_dpi_aware()  # UIA rects and the frame share physical screen pixels
    except Exception:
        pass
    try:
        _ensure_vendor()
        from ..act.mapping import Mapping
        from ..commands import quote

        import uiautomation as auto
        from uiautomation import uiautomation as U

        mapping = Mapping.for_frame(frame)
        fg = _foreground_window()
        actionable: list[tuple[str, str, int, int, int]] = []
        texts: list[tuple[str, int, int]] = []
        seen_pos: set[tuple[str, str, int, int]] = set()
        with auto.UIAutomationInitializerInThread():
            def take(hwnd: int, max_action: int, max_text: int) -> int:
                before = len(actionable)
                try:
                    act, txt = _collect(
                        auto, U, hwnd, mapping, frame, space, quote, max_action, max_text
                    )
                except Exception:
                    return 0
                for item in act:
                    key = (item[0], item[1], item[2], item[3])
                    if key not in seen_pos:
                        seen_pos.add(key)
                        actionable.append(item)
                texts.extend(txt)
                return len(actionable) - before

            if fg and not _ours(fg):
                take(fg, MAX_ACTIONABLE, MAX_TEXT)
                pop_left = MAX_POPUP
                for hwnd in _popup_windows(fg):
                    if pop_left <= 0:
                        break
                    pop_left -= take(hwnd, pop_left, 0)
            for hwnd in _taskbar_windows():
                if hwnd != fg:
                    take(hwnd, MAX_TASKBAR, 0)
        return _pack(actionable, texts, quote)
    except Exception:
        return []

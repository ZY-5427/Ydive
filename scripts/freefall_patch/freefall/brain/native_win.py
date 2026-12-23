"""Native Windows fast paths for the local voice patch: shell open + window focus.

- shell_open(target): open a URL, folder, file or Start-Menu app through the
  Windows shell (Explorer / default browser / associated app).
- focus_window(name): bring an existing visible window to the front by process
  alias, window title or exe name (ShowWindow + SetForegroundWindow), so common
  switches do not need taskbar icon hunting.

Never raises for "not found" without a short message the planner can act on.
"""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
import time
from ctypes import wintypes
from pathlib import Path

_ALIASES = {
    "微信": ("weixin", "wechat"),
    "weixin": ("weixin", "wechat"),
    "wechat": ("weixin", "wechat"),
    "edge": ("msedge",),
    "浏览器": ("msedge", "chrome", "firefox"),
    "资源管理器": ("explorer",),
    "文件资源管理器": ("explorer",),
    "文件夹": ("explorer",),
    "word": ("winword",),
    "excel": ("excel",),
    "ppt": ("powerpnt", "wps"),
    "powerpoint": ("powerpnt", "wps"),
    "prism": ("prism",),
    "zotero": ("zotero",),
    "zcode": ("zcode",),
    "记事本": ("notepad",),
    "计算器": ("calc", "calculatorapp", "calculator"),
    "设置": ("systemsettings",),
    "终端": ("windowsterminal", "powershell", "cmd"),
}

_SKIP_CLASSES = {
    "TkTopLevel",
    "TkChild",
    "Shell_TrayWnd",
    "Shell_SecondaryTrayWnd",
    "Progman",
    "WorkerW",
    "Windows.UI.Core.CoreWindow",
}

_user32 = None
_kernel32 = None
_shell32 = None
if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    _ENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_ENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.BringWindowToTop.argtypes = [wintypes.HWND]
    _user32.BringWindowToTop.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _shell32.ShellExecuteW.argtypes = [
        wintypes.HWND,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_int,
    ]
    _shell32.ShellExecuteW.restype = ctypes.c_void_p


def _class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(128)
    n = _user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value if n else ""


def _title(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(512)
    n = _user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value if n else ""


def _pid_of(hwnd: int) -> int:
    pid = wintypes.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _exe_stem(pid: int) -> str:
    h = _kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return ""
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        if _kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)) and buf.value:
            return Path(buf.value).stem
        return ""
    finally:
        _kernel32.CloseHandle(h)


def _find_window(name: str) -> dict | None:
    q = " ".join((name or "").split()).lower()
    if not q:
        return None
    aliases = tuple(dict.fromkeys((q,) + tuple(_ALIASES.get(q, ()))))
    candidates: list[tuple[int, int, int, int, str, str, int]] = []
    order = 0

    @_ENUMPROC
    def each(hwnd: int, _lp: int) -> bool:
        nonlocal order
        if not _user32.IsWindowVisible(hwnd):
            return True
        cls = _class_name(hwnd)
        if cls in _SKIP_CLASSES:
            return True
        title = _title(hwnd)
        if not title.strip():
            return True
        pid = _pid_of(hwnd)
        exe = _exe_stem(pid).lower()
        tl = title.lower()
        score = None
        if exe and exe in aliases:
            score = 0
        if tl == q:
            score = 1 if score is None else min(score, 1)
        elif q in tl:
            score = 2 if score is None else min(score, 2)
        if score is None and exe:
            for a in aliases:
                if len(a) >= 2 and a in exe:
                    score = 3
                    break
        if score is None:
            for a in aliases:
                if a != q and len(a) >= 2 and a in tl:
                    score = 4
                    break
        if score is not None:
            rect = wintypes.RECT()
            area = 0
            if _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                area = max(0, rect.right - rect.left) * max(0, rect.bottom - rect.top)
            candidates.append((score, -area, order, int(hwnd), title, exe, pid))
        order += 1
        return True

    _user32.EnumWindows(each, 0)
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[1], c[2]))
    _, _, _, hwnd, title, exe, pid = candidates[0]
    return {"hwnd": hwnd, "title": title, "exe": exe, "pid": pid}


def focus_window(name: str, dry_run: bool = False) -> str:
    if sys.platform != "win32":
        raise RuntimeError("window focus is only implemented on Windows")
    found = _find_window(name)
    if found is None:
        raise ValueError(f'no visible window matching "{name}"')
    label = f'"{found["title"]}" ({found["exe"] or "?"}, pid {found["pid"]})'
    if dry_run:
        return f"dry run: would focus window {label}"
    hwnd = found["hwnd"]
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        _user32.ShowWindow(hwnd, 5)  # SW_SHOW
    _user32.BringWindowToTop(hwnd)
    _user32.SetForegroundWindow(hwnd)
    time.sleep(0.12)
    if _user32.GetForegroundWindow() != hwnd:
        # The foreground lock can refuse a background process; a synthetic Alt
        # key tap is the standard one-off unlock.
        _user32.keybd_event(0xA4, 0x38, 0, 0)
        _user32.keybd_event(0xA4, 0x38, 0x0002, 0)
        _user32.SetForegroundWindow(hwnd)
        time.sleep(0.1)
    return f"focused window {label}"


def _normalize_path(s: str) -> str:
    home = Path.home()
    plain = {"桌面": "Desktop", "文档": "Documents", "下载": "Downloads",
             "desktop": "Desktop", "documents": "Documents", "downloads": "Downloads"}
    if s.strip() in plain:
        return str(home / plain[s.strip()])
    low = s.strip().lower()
    if low in plain:
        return str(home / plain[low])
    for prefix, folder in (("桌面", "Desktop"), ("文档", "Documents"), ("下载", "Downloads")):
        for sep in ("/", "\\"):
            head = prefix + sep
            if s.startswith(head):
                rest = s[len(head):].lstrip("\\/")
                return str(home / folder / rest)
    return os.path.expandvars(os.path.expanduser(s))


def _find_start_menu_shortcut(name: str) -> Path | None:
    q = name.lower().strip()
    if not q:
        return None
    dirs = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("ProgramData", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    exact: list[Path] = []
    partial: list[Path] = []
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            for p in d.rglob("*.lnk"):
                stem = p.stem.lower()
                if stem == q:
                    exact.append(p)
                elif q in stem:
                    partial.append(p)
        except OSError:
            continue
    pool = exact or partial
    if not pool:
        return None
    pool.sort(key=lambda p: (len(p.stem), str(p).lower()))
    return pool[0]


def resolve_open_target(target: str) -> tuple[str, str]:
    s = " ".join((target or "").split())
    if not s:
        raise ValueError('open needs a target, e.g. open "https://example.com" or open "桌面/data"')
    if re.match(r"^(https?://|mailto:)", s, re.I):
        return "url", s
    if re.match(r"^www\.", s, re.I):
        return "url", "https://" + s
    norm = _normalize_path(s)
    p = Path(norm)
    cands = [p] if p.is_absolute() else [
        Path.home() / "Desktop" / p,
        Path.home() / "Documents" / p,
        Path.home() / "Downloads" / p,
        p,
    ]
    for c in cands:
        try:
            if c.exists():
                return ("folder" if c.is_dir() else "file", str(c))
        except OSError:
            continue
    lnk = _find_start_menu_shortcut(s)
    if lnk is not None:
        return "app", str(lnk)
    # Built-in aliases / executable names on PATH (notepad, calc, explorer, wt...).
    candidates = [s]
    low = s.lower()
    if low in _ALIASES:
        candidates += list(_ALIASES[low])
    for cand in candidates:
        for exe in (cand, cand + ".exe"):
            found = shutil.which(exe)
            if found:
                return "app", found
    if low in ("设置", "settings"):
        return "app", "ms-settings:"
    return "app", s


def shell_open(target: str, dry_run: bool = False) -> str:
    if sys.platform != "win32":
        raise RuntimeError("shell open is only implemented on Windows")
    kind, res = resolve_open_target(target)
    if dry_run:
        return f'dry run: would open {kind}: "{res}"'
    try:
        os.startfile(res)  # type: ignore[attr-defined]
    except OSError:
        rc = _shell32.ShellExecuteW(None, "open", res, None, None, 1)
        if not rc or rc <= 32:
            raise RuntimeError(f'Windows could not open "{res}" (ShellExecuteW returned {rc})')
    label = {
        "url": "URL in default browser",
        "folder": "folder in Explorer",
        "file": "file",
        "app": "app",
    }.get(kind, kind)
    return f'opened {label}: "{res}"'


WM_CLOSE = 0x0010


def close_window(name: str = "", dry_run: bool = False) -> str:
    """Fastest, resolution-independent close: post WM_CLOSE directly to the target
    top-level window. This is the exact message Windows generates when the user
    clicks the top-right X button — no cursor movement, no pixel guessing, works
    identically at any DPI / resolution / multi-monitor layout and takes ~1 ms."""
    if sys.platform != "win32":
        raise RuntimeError("close is only implemented on Windows")
    q = (name or "").strip().lower()
    if q in ("", "current", "当前窗口", "当前", "这个窗口"):
        hwnd = int(_user32.GetForegroundWindow() or 0)
        cls = _class_name(hwnd)
        title = _title(hwnd)
        exe = _exe_stem(_pid_of(hwnd)).lower()
        if not hwnd or cls in _SKIP_CLASSES:
            raise ValueError("前台没有可关闭的目标窗口")
        found = {"hwnd": hwnd, "title": title, "exe": exe}
    else:
        found = _find_window(q)
        if found is None:
            raise ValueError(f'no visible window matching "{name}" to close')
    hwnd = found["hwnd"]
    label = f'"{found["title"]}"'
    if dry_run:
        return f"dry run: would close window {label}"
    if not _user32.IsWindow(hwnd):
        return f"Window {label} is already closed."
    _user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
    # Short, adaptive verification: poll up to 0.5s for window to disappear
    for _ in range(5):
        time.sleep(0.08)
        if not _user32.IsWindow(hwnd) or not _user32.IsWindowVisible(hwnd):
            return f"Closed window {label} (same as clicking top-right X). Verified closed."
    # One retry in case app was slow to process the first WM_CLOSE
    _user32.PostMessageW(wintypes.HWND(hwnd), WM_CLOSE, 0, 0)
    time.sleep(0.15)
    return f"Sent close command to window {label}."


SW_MAXIMIZE = 3
SW_RESTORE = 9


def maximize_window(name: str = "", dry_run: bool = False) -> str:
    """Maximize a window directly via ShowWindow(SW_MAXIMIZE). 1 ms, no Win+Up
    (never triggers Windows 11 Snap split-screen), no F11, resolution-independent."""
    if sys.platform != "win32":
        raise RuntimeError("maximize is only implemented on Windows")
    q = (name or "").strip().lower()
    if q in ("", "current", "当前窗口", "当前", "这个窗口", "浏览器", "browser"):
        hwnd = int(_user32.GetForegroundWindow() or 0)
        cls = _class_name(hwnd)
        title = _title(hwnd)
        exe = _exe_stem(_pid_of(hwnd)).lower()
        if q in ("浏览器", "browser"):
            # Prefer an existing browser window
            for b in ("edge", "msedge", "chrome", "浏览器", "firefox"):
                found_b = _find_window(b)
                if found_b is not None:
                    hwnd, title, exe = found_b["hwnd"], found_b["title"], found_b["exe"]
                    break
        elif not hwnd or cls in _SKIP_CLASSES:
            raise ValueError("前台没有可最大化的窗口，请说明窗口名，如 maximize \"Edge\"")
        found = {"hwnd": hwnd, "title": title, "exe": exe}
    else:
        found = _find_window(q)
        if found is None:
            raise ValueError(f'no visible window matching "{name}" to maximize')
    hwnd = found["hwnd"]
    label = f'"{found["title"]}"'
    if dry_run:
        return f"dry run: would maximize {label}"
    if not _user32.IsWindow(hwnd):
        return f"Window {label} is already closed."
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, SW_RESTORE)
    _user32.ShowWindow(hwnd, SW_MAXIMIZE)
    # Bring to front cleanly without relying on keyboard shortcuts
    try:
        focus_window(name or found["title"][:20], dry_run=False)
    except Exception:
        pass
    time.sleep(0.12)
    import ctypes
    from ctypes import wintypes
    class _WP(ctypes.Structure):
        _fields_ = [("flags", wintypes.UINT), ("showCmd", wintypes.UINT)]
    # Verify via IsZoomed
    zoomed = bool(_user32.IsZoomed(hwnd))
    return f'Maximized window {label} (IsZoomed={zoomed}). Full-size window, NOT F11 browser fullscreen.'


def restore_window(name: str = "", dry_run: bool = False) -> str:
    """Restore a maximized/minimized window to its normal size via ShowWindow(SW_RESTORE)."""
    if sys.platform != "win32":
        raise RuntimeError("restore is only implemented on Windows")
    q = (name or "").strip().lower()
    if q in ("", "current", "当前窗口", "当前", "这个窗口"):
        hwnd = int(_user32.GetForegroundWindow() or 0)
        title = _title(hwnd)
        exe = _exe_stem(_pid_of(hwnd)).lower()
        found = {"hwnd": hwnd, "title": title, "exe": exe}
    else:
        found = _find_window(q)
        if found is None:
            raise ValueError(f'no visible window matching "{name}" to restore')
    hwnd = found["hwnd"]
    label = f'"{found["title"]}"'
    if dry_run:
        return f"dry run: would restore {label}"
    _user32.ShowWindow(hwnd, SW_RESTORE)
    time.sleep(0.12)
    return f"Restored window {label} to normal window size."


def fullscreen_browser(dry_run: bool = False) -> str:
    """Toggle F11 immersive fullscreen ONCE for the frontmost browser window.
    Only used when user explicitly asks for F11 / hiding address bar / immersive fullscreen."""
    if dry_run:
        return "dry run: would press f11 once"
    # Use SendInput with proper scan code for F11 (0x7A)
    from ..act.windows import INPUT, _key_input
    arr = (INPUT * 2)(_key_input(vk=0x7A, scan=0x57, flags=0), _key_input(vk=0x7A, scan=0x57, flags=2))
    _user32.SendInput(2, arr, ctypes.sizeof(INPUT))
    time.sleep(0.25)
    return "Pressed F11 ONCE for browser immersive fullscreen (press again exits)."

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
import winreg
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
    "演示文稿": ("powerpnt",), "演示文稿1": ("powerpnt",), "powerpoint演示文稿": ("powerpnt",),
    "幻灯片": ("powerpnt",), "ppt演示文稿": ("powerpnt",), "演示": ("powerpnt",),
    "powerpoint": ("powerpnt", "wps"),
    "prism": ("prism",),
    "zotero": ("zotero",),
    "zcode": ("zcode",),
    "记事本": ("notepad",),
    "计算器": ("calc", "calculatorapp", "calculator"),
    "设置": ("systemsettings",),
    "终端": ("windowsterminal", "powershell", "cmd"),
    "edge": ("msedge", "microsoft edge"),
    "微软浏览器": ("msedge", "microsoft edge"),
    "microsoft edge": ("msedge", "microsoft edge"),
    "谷歌浏览器": ("chrome", "google chrome"),
    "chrome": ("chrome",),
    "浏览器": ("msedge", "chrome", "firefox"),
    "默认浏览器": ("msedge", "chrome", "firefox"),
    "火狐": ("firefox",),
    "firefox": ("firefox",),
    "wps": ("wps", "wps office"),
    "任务管理器": ("taskmgr",),
    "task manager": ("taskmgr",),
    "画图": ("mspaint", "paint"),
    "截图工具": ("snippingtool",),
    "设备管理器": ("devmgmt.msc",),
    "控制面板": ("control",),
    "cmd": ("cmd",),
    "命令提示符": ("cmd",),
    "powershell": ("powershell",),
}

# Windows shell namespace / special locations. `open "此电脑"` must go straight
# to This PC (drives view) via shell:MyComputerFolder — Win+E opens Home ("主文件夹")
# on Windows 11 and spawns a NEW window every press, which used to make the
# planner press Win+E 3 times when it could not see drive letters.
_SHELL_SPECIAL = {
    "此电脑": "shell:MyComputerFolder",
    "这台电脑": "shell:MyComputerFolder",
    "我的电脑": "shell:MyComputerFolder",
    "电脑": "shell:MyComputerFolder",
    "小电脑": "shell:MyComputerFolder",
    "this pc": "shell:MyComputerFolder",
    "my computer": "shell:MyComputerFolder",
    "computer": "shell:MyComputerFolder",
    "回收站": "shell:RecycleBinFolder",
    "recycle bin": "shell:RecycleBinFolder",
    "控制面板": "shell:ControlPanelFolder",
    "control panel": "shell:ControlPanelFolder",
    "网络": "shell:NetworkPlacesFolder",
    "网上邻居": "shell:NetworkPlacesFolder",
    "桌面": str(Path.home() / "Desktop"),
    "下载": str(Path.home() / "Downloads"),
    "文档": str(Path.home() / "Documents"),
}

# Known exe candidates for Start Menu fuzzy lookup + App Paths lookup.
_KNOWN_EXE_CANDIDATES = {
    "msedge": ("msedge.exe",),
    "microsoft edge": ("msedge.exe",),
    "edge": ("msedge.exe",),
    "浏览器": ("msedge.exe", "chrome.exe", "firefox.exe"),
    "默认浏览器": ("msedge.exe", "chrome.exe", "firefox.exe"),
    "chrome": ("chrome.exe",),
    "google chrome": ("chrome.exe",),
    "谷歌浏览器": ("chrome.exe",),
    "firefox": ("firefox.exe",),
    "火狐": ("firefox.exe",),
    "微信": ("weixin.exe", "wechat.exe"),
    "wechat": ("wechat.exe", "weixin.exe"),
    "weixin": ("weixin.exe",),
    "qq": ("qq.exe",),
    "word": ("winword.exe",),
    "excel": ("excel.exe",),
    "ppt": ("powerpnt.exe",),
    "powerpoint": ("powerpnt.exe",),
    "wps": ("wps.exe",),
    "记事本": ("notepad.exe",),
    "notepad": ("notepad.exe",),
    "画图": ("mspaint.exe",),
    "计算器": ("calc.exe",),
    "任务管理器": ("taskmgr.exe",),
    "taskmgr": ("taskmgr.exe",),
    "截图工具": ("snippingtool.exe",),
    "终端": ("wt.exe", "powershell.exe", "cmd.exe"),
    "terminal": ("wt.exe",),
}

# Applications where "open X" when X is ALREADY running should switch to the
# existing window instead of spawning another instance. (Office apps are
# deliberately NOT in this list: "open Word" often means a new document.)
_SINGLETON_SWITCH_APPS = {
    "msedge": ("msedge",),
    "edge": ("msedge",),
    "浏览器": ("msedge", "chrome", "firefox"),
    "默认浏览器": ("msedge", "chrome", "firefox"),
    "microsoft edge": ("msedge",),
    "chrome": ("chrome",),
    "google chrome": ("chrome",),
    "firefox": ("firefox",),
    "微信": ("weixin", "wechat"),
    "wechat": ("wechat", "weixin"),
    "weixin": ("weixin",),
    "qq": ("qq",),
    "记事本": ("notepad",),
    "notepad": ("notepad",),
    "计算器": ("calculatorapp", "calcapplication", "calc"),
    "calculator": ("calculatorapp", "calcapplication", "calc"),
    "任务管理器": ("taskmgr",),
    "taskmgr": ("taskmgr",),
    "任务管理": ("taskmgr",),
    "资源管理器": ("explorer",),
    "文件资源管理器": ("explorer",),
    "explorer": ("explorer",),
}

# Also match aliases when _find_window looks for a singleton app by exe stem.
_SINGLETON_TITLE_EXES = {
    "msedge": ("msedge",),
    "chrome": ("chrome",),
    "firefox": ("firefox",),
    "weixin": ("weixin", "wechat"),
    "wechat": ("wechat", "weixin"),
    "qq": ("qq",),
    "notepad": ("notepad",),
    "calculatorapp": ("calculatorapp", "applicationframehost"),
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
    _user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    _user32.AttachThreadInput.restype = wintypes.BOOL
    _kernel32.GetCurrentThreadId.argtypes = []
    _kernel32.GetCurrentThreadId.restype = wintypes.DWORD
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
    # Generic app descriptions like "PPT" / "演示文稿" / "左下那个PPT" — extract clean app keyword
    if found is None and sys.platform == "win32":
        for kw in ("演示文稿", "ppt", "powerpoint", "文档", "word", "表格", "excel", "腾讯会议", "会议", "微信"):
            if kw in (name or "").lower():
                found = _find_window(kw)
                if found:
                    break
    # Pronoun / generic fallback ("刚才那个文件夹", "刚才的窗口"): focus an already-open Explorer or recent app window
    if found is None and any(k in (name or "") for k in ("刚才", "上次", "那个", "之前")):
        cand_w = _visible_top_windows()
        exps = [(h, t) for (h, t, ex) in cand_w if ex == "explorer"]
        if exps:
            found = {"hwnd": exps[-1][0], "title": exps[-1][1], "exe": "explorer", "pid": 0}
    if found is None:
        raise ValueError(f'no visible window matching "{name}"')
    label = f'"{found["title"]}" ({found["exe"] or "?"}, pid {found["pid"]})'
    if dry_run:
        return f"dry run: would focus window {label}"
    hwnd = found["hwnd"]
    for _try_fg in range(4):
        _force_foreground(hwnd)
        if _user32.GetForegroundWindow() == hwnd:
            break
        time.sleep(0.25)
    return f"focused window {label} (foreground={_user32.GetForegroundWindow() == hwnd})"


def explorer_windows() -> list[dict]:
    """Visible File Explorer (CabinetWClass) windows with their window titles."""
    if sys.platform != "win32":
        return []
    out: list[dict] = []

    @_ENUMPROC
    def each(hwnd: int, _lp: int) -> bool:
        if _user32.IsWindowVisible(hwnd) and _class_name(hwnd) in ("CabinetWClass", "ExploreWClass"):
            out.append({"hwnd": int(hwnd), "title": _title(hwnd)})
        return True

    _user32.EnumWindows(each, 0)
    return out


def focus_explorer(dry_run: bool = False) -> str:
    """Bring an ALREADY OPEN Explorer window to the front (never spawns a new one)."""
    wins = explorer_windows()
    if not wins:
        raise ValueError("no Explorer window is currently open")
    hwnd = wins[0]["hwnd"]
    title = wins[0]["title"]
    if dry_run:
        return f"dry run: would focus Explorer {title!r}"
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)
    else:
        _user32.ShowWindow(hwnd, 5)
    _user32.BringWindowToTop(hwnd)
    _user32.SetForegroundWindow(hwnd)
    time.sleep(0.08)
    if _user32.GetForegroundWindow() != hwnd:
        _tap_alt_tagged()
        _user32.SetForegroundWindow(hwnd)
        time.sleep(0.08)
    return f"focused existing Explorer window {title!r} (no new window spawned)"


def foreground_window_desc() -> str:
    """Short 'title (process)' of the current foreground window for prompt context."""
    if sys.platform != "win32":
        return "unknown"
    try:
        hwnd = int(_user32.GetForegroundWindow() or 0)
        if not hwnd:
            return "none"
        title = _title(hwnd) or _class_name(hwnd)
        exe = _exe_stem(_pid_of(hwnd)).lower() or "?"
        return f'"{title[:60]}" ({exe})'
    except Exception:
        return "unknown"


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
    """Find a user-facing Start Menu shortcut. NEVER returns Startup scripts
    (e.g. wa-edge-debug.lnk) or uninstallers; exact stem beats partial match,
    and partial match requires a >=2-char (CJK) / >=3-char query."""
    q_raw = name.lower().strip()
    q_variants = {q_raw}
    for alias in _ALIASES.get(q_raw, ()):
        if len(alias) >= 2:
            q_variants.add(alias.lower())
    # Human-readable names that shortcuts actually use
    human_names = {
        "msedge": ("microsoft edge", "edge"),
        "edge": ("microsoft edge", "edge"),
        "浏览器": ("microsoft edge", "edge"),
        "wps": ("wps office", "wps"),
        "记事本": ("notepad", "记事本"),
    }.get(q_raw, ())
    q_variants.update(human_names)
    q_variants = {v for v in q_variants if v}
    q_lens = {
        v: (2 if any("一" <= c <= "鿿" for c in v) else (2 if v in ("qq", "yy", "ps", "pr", "ae") else 3))
        for v in q_variants
    }
    if len(q_raw) < 2:
        return None

    dirs = [
        Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs",
        Path(os.environ.get("ProgramData", "")) / "Microsoft/Windows/Start Menu/Programs",
    ]
    exact: list[tuple[int, Path]] = []
    partial: list[tuple[int, Path]] = []
    for d in dirs:
        if not d.is_dir():
            continue
        for root, _subdirs, files in os.walk(d):
            # NEVER look inside Startup (self-start scripts/debug launchers)
            if os.path.basename(root).lower() == "startup":
                continue
            for fn in files:
                if not fn.lower().endswith(".lnk"):
                    continue
                low_fn = fn.lower()
                if any(bad in low_fn for bad in ("uninstall", "卸载", "debug", "调试", "readme", "文档说明", "官网")):
                    continue
                stem = Path(fn).stem.lower()
                if not all(ch.isprintable() for ch in stem):
                    continue
                p = Path(root) / fn
                for q in q_variants:
                    if len(q) < q_lens[q]:
                        continue
                    if stem == q:
                        exact.append((len(stem), p))
                    elif q in stem:
                        # Penalize longer unrelated names (e.g. "Edge update" vs "Edge")
                        partial.append((len(stem), p))
    pool = sorted(exact) if exact else sorted(partial)
    return pool[0][1] if pool else None


def _lookup_app_path(exe_file: str) -> str | None:
    """Resolve an exe via Windows App Paths registry (HKCU then HKLM)."""
    key_suffix = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths" + "\\" + exe_file
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, key_suffix) as k:
                val, _ = winreg.QueryValueEx(k, "")
                val = os.path.expandvars(str(val or "").strip().strip('"'))
                if val and Path(val).exists():
                    return val
        except OSError:
            continue
    # Fallback well-known browser/system install locations
    known_dirs = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application",
        r"C:\Program Files\Microsoft\Edge\Application",
        r"C:\Program Files\Google\Chrome\Application",
        r"C:\Program Files (x86)\Google\Chrome\Application",
        r"C:\Program Files\Mozilla Firefox",
        os.environ.get("ProgramData", r"C:\ProgramData") + r"\Microsoft\WindowsApps",
        os.path.expandvars(r"%LOCALAPPDATA%\Microsoft\WindowsApps"),
        r"C:\Windows\System32",
    ]
    for kd in known_dirs:
        cand = Path(kd) / exe_file
        if cand.exists():
            return str(cand)
    return None


def _resolve_exe_candidates(cands) -> str | None:
    for c in cands:
        cl = c.lower().removesuffix(".exe")
        # Explicit .msc / .cpl system snap-ins live in System32
        if c.lower().endswith((".msc", ".cpl")):
            sys_p = Path(r"C:\Windows\System32") / c
            if sys_p.exists():
                return str(sys_p)
            continue
        found = shutil.which(c) or shutil.which(cl + ".exe")
        if found and Path(found).exists():
            return found
        ap = _lookup_app_path(cl + ".exe")
        if ap:
            return ap
    return None


_ALIASES.update({
    "腾讯会议": ("wemeetapp.exe",),
    "我的腾讯会议": ("wemeetapp.exe",),
    "会议软件": ("wemeetapp.exe",),
})


def resolve_open_target(target: str) -> tuple[str, str]:
    s = " ".join((target or "").split()).strip('"“”').rstrip("。！？.!?").strip()
    if not s:
        raise ValueError('open needs a target, e.g. open "https://example.com" or open "桌面/data"')
    if s.lower() in _SHELL_SPECIAL:
        res_s = _SHELL_SPECIAL[s.lower()]
        return ("folder" if res_s.startswith("shell:") is False else "special"), res_s
    # Drive root like C盘 / C: / 我的C盘 / 此电脑的C盘 / 本地磁盘 (C:) -> open drive root
    m_drv = re.fullmatch(
        r"(?:我的|此电脑的?|这台电脑的?|电脑里的?|本地磁盘)?\s*([a-zA-Z])\s*(?:盘|:|：)(?:[\\/])?",
        s,
    ) or re.fullmatch(
        r"本地磁盘\s*[（(]\s*([a-zA-Z])\s*[:：]\s*[)）]",
        s,
    )
    if m_drv:
        drive = m_drv.group(1).upper() + ":\\"
        if os.path.isdir(drive):
            return "folder", drive
    if re.match(r"^(https?://|mailto:|shell:)", s, re.I):
        import urllib.parse as _up
        # Encode non-ASCII query/path (e.g. Chinese keywords) so os.startfile opens cleanly
        if not s.lower().startswith("shell:") and any(ord(ch) > 127 for ch in s):
            parts_u = _up.urlsplit(s)
            path_u = _up.quote(parts_u.path, safe="/%:@-._~!$&'()*+,;=")
            q_u = _up.quote(parts_u.query, safe="=&%/?@:+,;-._~")
            s = _up.urlunsplit((parts_u.scheme, parts_u.netloc, path_u, q_u, parts_u.fragment))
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
    # Built-in aliases / executable names on PATH or Windows App Paths registry.
    # Resolve EXEs BEFORE Start-Menu fuzzy lookup so "Edge" never hits a random
    # Startup script like wa-edge-debug.lnk or an unrelated shortcut.
    low = s.lower()
    candidates = [s]
    if low in _ALIASES:
        candidates += list(_ALIASES[low])
    exe_cands = []
    for cand in candidates:
        exe_cands.append(cand if cand.lower().endswith((".exe", ".msc", ".cpl")) else cand + ".exe")
        if cand in candidates:
            exe_cands.append(cand)
    exe_cands.extend(_KNOWN_EXE_CANDIDATES.get(low, ()))
    resolved_exe = _resolve_exe_candidates(exe_cands)
    if resolved_exe:
        return "app", resolved_exe
    lnk = _find_start_menu_shortcut(s)
    if lnk is not None:
        return "app", str(lnk)
    if low in ("设置", "settings", "windows设置"):
        return "app", "ms-settings:"
    if low in ("画图", "paint", "mspaint"):
        return "app", "shell:AppsFolder\\Microsoft.Paint_8wekyb3d8bbwe!App"
    # Last-resort for exact ASCII exe-like names ONLY; anything else raises a clear
    # error so the planner uses Start search / desktop icon instead of ShellExecute rc=2.
    if re.fullmatch(r"[A-Za-z0-9_.\-]{2,60}", s) and not s.lower().endswith(".exe"):
        exe_ap = _lookup_app_path(s.lower() + ".exe")
        if exe_ap:
            return "app", exe_ap
    if re.fullmatch(r"[A-Za-z0-9_.\- ]+\.(exe|msc|cpl|bat|cmd|lnk)", s, re.I):
        return "app", s
    raise ValueError(f'找不到应用或路径 "{target}"（不在开始菜单、App Paths 或常见路径中）')


def _tap_alt_tagged() -> None:
    """Tap Left Alt via SendInput carrying OUR_TAG so UserInputMonitor ignores it (no self-interrupt)."""
    try:
        from ..act.windows import INPUT, _key_input, KEYEVENTF_KEYUP
        arr = (INPUT * 2)()
        arr[0] = _key_input(0xA4, 0x38, 0)
        arr[1] = _key_input(0xA4, 0x38, KEYEVENTF_KEYUP)
        _user32.SendInput(2, arr, ctypes.sizeof(INPUT))
    except Exception:
        pass


def _force_foreground(hwnd: int) -> None:
    """Bring a window to the foreground reliably even against Windows foreground lock."""
    if not hwnd:
        return
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        _user32.ShowWindow(hwnd, 5)  # SW_SHOW
    _user32.BringWindowToTop(hwnd)
    _user32.SetForegroundWindow(hwnd)
    time.sleep(0.06)
    if _user32.GetForegroundWindow() != hwnd:
        # Synthetic Alt tap + AttachThreadInput unlock
        cur_tid = _kernel32.GetCurrentThreadId()
        fg_tid = _user32.GetWindowThreadProcessId(_user32.GetForegroundWindow(), None)
        if fg_tid and fg_tid != cur_tid:
            _user32.AttachThreadInput(cur_tid, fg_tid, True)
        _tap_alt_tagged()
        _user32.SetForegroundWindow(hwnd)
        _user32.BringWindowToTop(hwnd)
        if fg_tid and fg_tid != cur_tid:
            _user32.AttachThreadInput(cur_tid, fg_tid, False)
        time.sleep(0.08)



def _is_drive_root_title(title: str, drive_letter: str) -> bool:
    """True ONLY for a root drive window title like '本地磁盘 (C:)' / 'C:' / '系统 (C:)' / 'Local Disk (C:)'.

    Never match folder windows whose full path happens to contain 'c:'!
    """
    t = (title or "").strip().lower()
    dl = drive_letter.lower()  # e.g. 'c:'
    if not t:
        return False
    # Exact drive letter forms
    if t == dl or t == dl.rstrip(":"):
        return True
    # Parenthesized drive letter at the end: "本地磁盘 (C:)", "系统(C:)", "Local Disk (C:)"
    if re.search(r"[（(]\s*" + re.escape(dl) + r"\s*[)）]$", t):
        return True
    # Bare Chinese drive root: "C盘" / "c 盘"
    if re.fullmatch(re.escape(drive_letter[0].lower()) + r"\s*盘", t):
        return True
    return False

def _explorer_titles() -> dict[int, str]:
    return {w["hwnd"]: w["title"] for w in explorer_windows()}


_THIS_PC_TITLES = {"此电脑", "我的电脑", "这台电脑", "this pc"}


def _is_this_pc_title(title: str) -> bool:
    t = (title or "").strip().lower()
    return t in _THIS_PC_TITLES or t.startswith("此电脑 ") or t.startswith("this pc ")


def _visible_top_windows() -> list[tuple[int, str, str]]:
    """All visible non-tool top-level app windows: (hwnd, title, exe_stem_lower)."""
    out: list[tuple[int, str, str]] = []

    @_ENUMPROC
    def each(hwnd: int, _lp: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        cls = _class_name(hwnd)
        if cls in _SKIP_CLASSES or _user32.GetWindowLongW(hwnd, -20) & 0x80:
            return True
        title = _title(hwnd)
        if not title.strip():
            return True
        out.append((int(hwnd), title, (_exe_stem(_pid_of(hwnd)) or "").lower()))
        return True

    _user32.EnumWindows(each, 0)
    return out


def _window_matches_app(exe_stem: str, title: str, exe_names: tuple[str, ...], target_hint: str = "") -> bool:
    ex = (exe_stem or "").lower()
    names_low = {e.lower() for e in exe_names}
    if ex in names_low:
        if "explorer" in names_low:
            cls_check = True
        return True
    # Store / packaged apps (Notepad on Win11 can run under packaged exe or ApplicationFrameHost)
    if ex in ("applicationframehost", "notepad", "calculatorapp") and (
        names_low & {"notepad", "calculatorapp", "calc"}
    ):
        tl = title.lower()
        return (
            "记事本" in title or "notepad" in tl
            if "notepad" in names_low
            else ("计算器" in title or "calculator" in tl)
        )
    return False


def _do_shell_open(res: str) -> None:
    try:
        os.startfile(res)  # type: ignore[attr-defined]
    except OSError:
        rc = _shell32.ShellExecuteW(None, "open", res, None, None, 1)
        if not rc or rc <= 32:
            raise RuntimeError(f'Windows could not open "{res}" (ShellExecuteW returned {rc})')


def _bring_any_to_front(cands: list[tuple[int, str]]) -> str | None:
    if not cands:
        return None
    hwnd, title = cands[0]
    _force_foreground(hwnd)
    return title


def shell_open(target: str, dry_run: bool = False) -> str:
    """Open a URL / folder / file / app and ALWAYS bring its window to the foreground.

    Rules that prevent every 'opened in taskbar but hidden' or 'spawned 5 windows' bug:
    - For singleton apps (browsers, WeChat, Notepad, Calculator, Task Manager): if a
      window of that app is ALREADY open, focus it to the front instead of launching again.
    - For special folders (此电脑, 回收站, 控制面板): if already open, focus it to front.
    - After launching a new window, poll up to 3.5s to find the NEW window and force it
      to the foreground (bypassing Windows foreground-lock via AttachThreadInput + Alt tap).
    - URLs open in default browser; we do NOT force-focus for URLs (browser handles itself,
      and stealing focus on URL open is unnecessary if user keeps working)."""
    if sys.platform != "win32":
        raise RuntimeError("shell open is only implemented on Windows")
    kind, res = resolve_open_target(target)
    low = (target or "").strip().lower()
    if dry_run:
        return f'dry run: would open {kind}: "{res}"'

    # Universal fuzzy pre-check: if user gave a descriptive target that matches an ALREADY-OPEN window
    # (e.g. "任务栏的植物大战僵尸", "C盘植物大战僵尸", "刚才那个文档"), focus that existing window instead of
    # spawning a duplicate OR accidentally opening C:\ root!
    try:
        from .focus_track import find_matching_open_window, ensure_focus_for_input
        raw_target_t = (target or "").strip()
        is_pure_drive_root = bool(re.fullmatch(r"(?:我的|此电脑的?)?\s*[a-zA-Z]\s*(?:盘|:|：)", raw_target_t))
        if not is_pure_drive_root:
            match_w = find_matching_open_window(raw_target_t, min_score=70)
            if match_w:
                hwnd_m = int(match_w["hwnd"])
                # Do not hijack the taskbar itself or tiny windows; _force_foreground restores minimized ones
                _force_foreground(hwnd_m)
                ok_f, _msg_f = ensure_focus_for_input(hwnd_m, is_browser_target=(match_w.get("exe") in ("msedge", "chrome", "firefox")), timeout_s=1.5)
                if ok_f:
                    return f'focused ALREADY-OPEN matching window "{match_w["title"]}" to the FOREGROUND (matched user description {target!r}; did NOT open a new window or C:\\)'
    except Exception:
        pass

    # --- Special folders: This PC, Recycle Bin, Control Panel, Desktop/Downloads/Documents ---
    if kind == "special" or (kind == "folder" and os.path.isdir(res)):
        is_this_pc = res.lower() == "shell:mycomputerfolder"
        # Drive root like C:\ has basename "c:" while Explorer titles it "本地磁盘 (C:)" or "C:"
        is_drive_root = bool(re.fullmatch(r"[a-zA-Z]:\\", res))
        drive_letter = res[0].upper() + ":" if is_drive_root else ""
        before_exp = _explorer_titles()
        if is_this_pc:
            existing = [(h, t) for h, t in before_exp.items() if _is_this_pc_title(t)]
        elif low in ("回收站", "recycle bin"):
            existing = [(h, t) for h, t in before_exp.items() if "回收站" in t]
        elif is_drive_root:
            existing = [(h, t) for h, t in before_exp.items() if _is_drive_root_title(t, drive_letter)]
        else:
            want_t = os.path.basename(os.path.normpath(res)).lower()
            norm_res_low = os.path.normpath(res).lower()
            existing = [
                (h, t) for h, t in before_exp.items()
                if (len(want_t) >= 2 and (want_t in t.lower() or norm_res_low in t.lower())) or t.lower().endswith(" - " + want_t)
            ]
        if existing:
            t = _bring_any_to_front(existing)
            return f'focused ALREADY-OPEN window "{t}" to the foreground — no new window opened, task complete'

        rc = _shell32.ShellExecuteW(None, "open", res, None, None, 1)
        if not rc or rc <= 32:
            _do_shell_open(res)
        found_t = None
        for _ in range(35):  # up to 3.5s
            time.sleep(0.1)
            cur = _explorer_titles()
            if is_this_pc:
                news = [(h, t) for h, t in cur.items() if (h not in before_exp and _is_this_pc_title(t))]
            elif low in ("回收站", "recycle bin"):
                news = [(h, t) for h, t in cur.items() if (h not in before_exp and "回收站" in t)]
            elif is_drive_root:
                news = [(h, t) for h, t in cur.items() if h not in before_exp and _is_drive_root_title(t, drive_letter)]
            else:
                want_t = os.path.basename(os.path.normpath(res)).lower()
                news = [(h, t) for h, t in cur.items() if h not in before_exp and (want_t in t.lower() or len(want_t) < 2)]
                # Fallback after 1.2s: ANY brand-new CabinetWClass Explorer window that wasn't open before
                if not news and _ > 12:
                    news = [(h, t) for h, t in cur.items() if h not in before_exp]
            if news:
                found_t = _bring_any_to_front(news)
                break
        if found_t:
            return f'opened and brought to FOREGROUND: "{found_t}" (already open & in front, do NOT open again)'
        return f'opened "{res}" (folder launch requested; check next screenshot for window)'

    # --- Regular apps (kind == app) ---
    if kind == "app" and res.lower().startswith("ms-settings:"):
        _do_shell_open(res)
        return f'opened settings page: "{res}"'
    if kind == "app" and res.lower().startswith("shell:appsfolder"):
        _do_shell_open(res)
        pre_hwnds_app = {w[0] for w in _visible_top_windows()}
        for _ in range(25):
            time.sleep(0.15)
            new_wins = [(h, t) for (h, t, ex) in _visible_top_windows() if h not in pre_hwnds_app]
            if new_wins:
                t = _bring_any_to_front(new_wins)
                return f'opened app via {res} and brought window "{t}" to FOREGROUND'
        return f'opened shell app: "{res}"'

    singleton_exes: tuple[str, ...] | None = None
    target_exe_stem = ""
    if kind == "app" and res.lower().endswith(".exe"):
        target_exe_stem = Path(res).stem.lower()
    if low in _SINGLETON_SWITCH_APPS:
        singleton_exes = _SINGLETON_SWITCH_APPS[low]
    elif target_exe_stem and target_exe_stem in _SINGLETON_SWITCH_APPS:
        singleton_exes = _SINGLETON_SWITCH_APPS[target_exe_stem]

    pre_snap = _visible_top_windows()
    pre_hwnds = {w[0] for w in pre_snap}

    if singleton_exes:
        existing = [
            (h, t) for (h, t, ex) in pre_snap
            if _window_matches_app(ex, t, singleton_exes, target_hint=low)
        ]
        # Do not hijack user's existing browser window for "打开浏览器" — only focus it,
        # which is exactly what "打开浏览器" means when Edge is already running.
        if existing:
            t = _bring_any_to_front(existing)
            return f'switched to ALREADY-RUNNING app window "{t}" in foreground (did not launch duplicate)'

    _do_shell_open(res)

    if kind == "app" and target_exe_stem:
        ex_names = singleton_exes or (target_exe_stem,)
        for _ in range(35):  # up to 3.5s
            time.sleep(0.1)
            wins = _visible_top_windows()
            news = [
                (h, t) for (h, t, ex) in wins
                if h not in pre_hwnds and _window_matches_app(ex, t, ex_names, target_hint=low)
            ]
            if news:
                t = _bring_any_to_front(news)
                return f'opened app "{Path(res).name}" and brought window "{t}" to the FOREGROUND (task complete, do NOT open again)'
        # App launched but window not yet detected (slow start)
        return f'launched "{res}" (window still starting; do NOT open again — switch with window command if needed)'

    # --- Universal foreground bringer for .lnk apps, UWP apps, non-exe targets (WPS, Tencent Meeting, DingTalk, etc.) ---
    # ROOT DESIGN RULE: user asked to OPEN/SHOW something -> it must be shown in the foreground, never left flashing on taskbar.
    # (Only URL opens are handled by the browser's own tab switch above, and we ALSO bring the browser window forward for URLs.)
    target_hint = re.sub(r"[.\s]+$", "", (target or "").strip().lower())
    # Known executable names associated with this app target (to match process stem of spawned window)
    exe_stems_hint: set[str] = set()
    if target_exe_stem:
        exe_stems_hint.add(target_exe_stem)
    if low in _ALIASES:
        for a in _ALIASES[low]:
            exe_stems_hint.add(a.lower().removesuffix(".exe"))
    # Also known app mapping (腾讯会议 -> wemeetapp, 钉钉 -> dingtalk, 飞书 -> feishu, WPS -> wps)
    _COMMON_PROC_MAP = {
        "腾讯会议": ("wemeetapp", "wemeet", "tencentmeeting"),
        "会议": ("wemeetapp", "wemeet"),
        "钉钉": ("dingtalk",),
        "飞书": ("feishu", "lark"),
        "wps": ("wps", "wpsoffice", "et", "wpp"),
        "steam": ("steam",),
        "企业微信": ("wxwork",),
    }
    if target_hint in _COMMON_PROC_MAP:
        exe_stems_hint.update(_COMMON_PROC_MAP[target_hint])
    for wn_list in (_SINGLETON_SWITCH_APPS.get(low, ()),):
        exe_stems_hint.update(w.lower().removesuffix(".exe") for w in wn_list)

    # URL opens: bring browser window to front and VERIFY GetForegroundWindow actually switched.
    if kind == "url":
        browser_hwnd = None
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            time.sleep(0.25)
            try:
                bws = [(h, t) for (h, t, ex) in _visible_top_windows() if ex in ("msedge", "chrome", "firefox", "360se", "360chrome")]
                if bws:
                    # Prefer a newly created browser window; else the most recently active existing browser window (first in Z-order)
                    new_bws = [(h, t) for (h, t) in bws if h not in pre_hwnds]
                    browser_hwnd = (new_bws[0] if new_bws else bws[0])[0]
                    _force_foreground(browser_hwnd)
                    time.sleep(0.2)
                    if int(_user32.GetForegroundWindow() or 0) == int(browser_hwnd):
                        return (
                            f'BROWSER_VERIFIED_FOREGROUND: opened "{res}" in browser and VERIFIED browser window '
                            f'(hwnd={browser_hwnd}) IS NOW THE FOREGROUND WINDOW. You can safely type now.'
                        )
            except Exception:
                pass
        return (
            f'WARNING: URL "{res}" was handed to default browser, but foreground window is STILL '
            f'{_title(int(_user32.GetForegroundWindow() or 0))!r} (not browser)! Before typing anything, run `window "Edge"` (or Edge/Chrome title) '
            f'to bring browser to front and verify FOREGROUND NOW shows browser.'
        )

    # For apps / files / folders opened via .lnk or custom handlers: poll up to 5s for a new visible window and force front
    found_t_app = None
    for _ in range(40):  # up to 5.0s (heavy apps like Tencent Meeting can take 2-4s to create main window)
        time.sleep(0.12)
        try:
            wins = _visible_top_windows()
        except Exception:
            continue
        news = []
        for (h, t, ex) in wins:
            if h in pre_hwnds:
                continue
            # Ignore tiny utility/splash/toast windows that stay alive after the main app window
            # Prefer matching by exe stem or app name in window title
            ex_l = (ex or "").lower()
            t_l = (t or "").lower()
            match_ex = any(s and (s in ex_l or ex_l.startswith(s)) for s in exe_stems_hint)
            match_title = len(target_hint) >= 2 and target_hint in t_l
            if match_ex or match_title:
                news.append((h, t))
        if not news and _ > 6:
            # Fallback: app was ALREADY open (minimized to taskbar before launch) -> its hwnd is in pre_hwnds.
            # Match visible windows of this app's process/title and bring them forward anyway.
            for (h, t, ex) in wins:
                ex_l = (ex or "").lower()
                t_l = (t or "").lower()
                if any(s and s in ex_l for s in exe_stems_hint if len(s) >= 4) or (len(target_hint) >= 2 and target_hint in t_l):
                    news.append((h, t))
        if news:
            # Give app 150ms to finish initializing its main window, then force foreground
            time.sleep(0.15)
            found_t_app = _bring_any_to_front(news)
            # Double-check foreground took effect (against Windows foreground lock); retry once
            if _user32.GetForegroundWindow() not in [h for (h, _t) in news]:
                _bring_any_to_front(news)
            return f'opened and brought window "{found_t_app}" to the FOREGROUND in front of all other windows (task complete, do NOT open again)'

    return (
        f'launched "{res}" and watched up to 5s, window not yet visible (may still be loading in taskbar). '
        f'Do NOT run open again — issue window "{target or "应用"}" or press its taskbar icon once to bring it to the FOREGROUND.'
    )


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

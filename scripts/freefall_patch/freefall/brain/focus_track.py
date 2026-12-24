"""Universal window matching & input-focus protection (works for ANY app / folder / site).

Two core responsibilities:
1. Fuzzy matching of user-spoken window descriptions ("任务栏的C盘植物大战僵尸", "刚才那个文档",
   "我的Edge") to an ALREADY-OPEN top-level window — by extracting meaningful name tokens and
   scoring against window title + process name, ignoring filler words like 我的/打开/任务栏/C盘.
2. Focus verification before keyboard input: never send text/Return into whatever window happens
   to be in front when we already know which window was opened/focused for this task.
"""

from __future__ import annotations

import ctypes
import re
import sys
import time

_u32 = ctypes.windll.user32 if sys.platform == "win32" else None

BROWSER_EXES = {"msedge", "chrome", "firefox", "360se", "360chrome", "brave", "vivaldi", "opera", "arc"}

# Generic filler words that carry no window-identity info and cause false matches (e.g. "C盘" alone
# must NOT cause every folder with a C:\ path in its title to match!).
_FILLER_TOKENS = (
    "我的", "打开", "切到", "切出", "切换", "任务栏", "最前面", "最前", "前面", "前台",
    "窗口", "标签页", "文件夹", "那个", "这个", "刚才", "上次", "里面", "里面那个", "里",
    "请帮我", "请你", "帮我", "请", "一个", "一下", "把", "将", "的", "了", "在", "去", "浏览器", "文件夹", "文档", "软件", "应用", "程序", "官网",
)


def foreground_hwnd() -> int:
    if _u32 is None:
        return 0
    return int(_u32.GetForegroundWindow() or 0)


def browser_windows() -> list[tuple[int, str]]:
    try:
        from .native_win import _visible_top_windows
        return [(h, t) for (h, t, ex) in _visible_top_windows() if (ex or "").lower() in BROWSER_EXES]
    except Exception:
        return []


def window_hwnd_info(hwnd: int) -> tuple[str, str]:
    if not hwnd or _u32 is None:
        return "", ""
    try:
        from .native_win import _title, _exe_stem, _pid_of
        return _title(hwnd), (_exe_stem(_pid_of(hwnd)) or "").lower()
    except Exception:
        return "", ""


def extract_name_tokens(target: str) -> list[str]:
    """Extract discriminative name tokens from any user target description.
    Strips drive letters/盘 anywhere ("C盘植物大战僵尸" -> "植物大战僵尸"), filler words ("我的/打开/任务栏/窗口"), etc.
    """
    s = (target or "").strip().lower()
    # Remove drive patterns ANYWHERE: "c盘", "c:", "c:\" when NOT a bare drive query
    s = re.sub(r"(?<![a-z0-9])[a-z]\s*(?:盘|[:：]\s*[\/]?)", " ", s)
    for w in _FILLER_TOKENS + ("c盘", "d盘", "e盘", "f盘"):
        s = s.replace(w, " ")
    parts = [p for p in re.split(r"[\s,，。.!！?？、:：;；/\'\"“”‘’（）()【】\[\]]+", s) if len(p) >= 2]
    return list(dict.fromkeys(parts))


def find_matching_open_window(target: str, min_score: int = 70) -> dict | None:
    """Find the best ALREADY-OPEN top-level window matching user's target description.
    Returns {'hwnd', 'title', 'exe', 'pid', 'score'} or None."""
    if _u32 is None:
        return None
    try:
        from .native_win import _visible_top_windows
    except Exception:
        return None

    tokens = extract_name_tokens(target)
    raw = (target or "").lower().strip()
    best = None
    for hwnd, title, exe in _visible_top_windows():
        tl = (title or "").lower()
        exl = (exe or "").lower()
        score = 0
        if raw and len(raw) >= 2 and raw in tl:
            score = 100
        for tok in tokens:
            if tok in tl:
                score += 75 if len(tok) >= 3 else 55
            elif tok in exl:
                score += 30
        # Penalize Explorer folders ONLY slightly less if tokens match title directly — exact token hits win
        if score >= min_score and (best is None or score > best["score"]):
            best = {"hwnd": hwnd, "title": title, "exe": exl, "score": score}
    return best


def ensure_focus_for_input(target_hwnd: int, is_browser_target: bool = False, timeout_s: float = 1.5) -> tuple[bool, str]:
    """Bring expected target window (or target browser class) to foreground and verify.
    Returns (ok, message). If impossible, returns False — caller MUST NOT send keystrokes."""
    if _u32 is None:
        return True, ""
    try:
        from .native_win import _force_foreground
    except Exception:
        return True, ""

    cur = foreground_hwnd()
    if target_hwnd and cur == target_hwnd:
        return True, ""
    if is_browser_target and cur:
        _t, ex = window_hwnd_info(cur)
        if ex in BROWSER_EXES:
            return True, ""

    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if target_hwnd and _u32.IsWindow(target_hwnd):
            _force_foreground(target_hwnd)
        elif is_browser_target:
            bws = browser_windows()
            if bws:
                target_hwnd = bws[0][0]
                _force_foreground(target_hwnd)
        for _ in range(10):
            time.sleep(0.1)
            cur = foreground_hwnd()
            if target_hwnd and cur == target_hwnd:
                return True, f"已自动将目标窗口切回前台并确认焦点（{time.monotonic()-t0:.1f}s）"
            if is_browser_target and cur:
                _t, ex = window_hwnd_info(cur)
                if ex in BROWSER_EXES:
                    return True, "已自动切回浏览器窗口并确认焦点"

    t_title, t_ex = window_hwnd_info(foreground_hwnd())
    return False, (
        f"无法把目标窗口切到前台（当前前台仍是 [{t_title}] / {t_ex}）。"
        f"为防止把文字误打进无关窗口或聊天框，系统已拦截本次键盘输入！"
        f"请先切到目标窗口并确认焦点后再继续。"
    )


def browser_has_text_focus() -> bool:
    try:
        from .uia_win import _uia_setup
        auto, _ = _uia_setup()
        with auto.UIAutomationInitializerInThread():
            fc = auto.GetFocusedControl()
            if fc is None:
                return False
            return int(fc.ControlType) in (50004, 50003)
    except Exception:
        return True

"""Browser tab tracker for preventing duplicate link / video opening.

Problem this solves (universal across any browser / site):
When the planner clicks a link/card that opens a BACKGROUND new tab, the current
tab's pixels often do NOT change, so `settle` returns early reporting "No new
screen change". The planner then assumes the click failed, clicks the listing
tab (going back), and clicks the same link AGAIN — opening two identical videos
or pages.

This helper (read-only UI Automation, ~30 ms, never moves the mouse):
  1. Reads the live list of open tabs in a browser window (title, index, is_selected,
     rect, hwnd) via UIA TabItem (ControlType 50019).
  2. Compares before/after tab snapshots to detect a newly opened tab even when the
     visible canvas pixels stayed identical.
  3. Switches to a newly opened target tab using keyboard Ctrl+<N> (browser built-in
     shortcut for tabs 1..9, UIA SelectionItemPattern fallback for >=10) — only when
     we detected an unactivated new tab matching the task's open/play intent.
  4. Tracks opened target signatures (link title / URL) so repeated attempts to click
     the same link or go back to the list tab are locally intercepted with clear proof.
"""

from __future__ import annotations

import ctypes
import re
import time
from ctypes import wintypes

_u32 = ctypes.WinDLL("user32", use_last_error=True) if __import__("sys").platform == "win32" else None

BROWSER_EXES = {
    "msedge", "chrome", "firefox", "brave", "360chrome", "360se", "qqbrowser",
    "sogouexplorer", "vivaldi", "opera", "arc",
}


def _norm(s: str) -> str:
    s = (s or "").lower().strip()
    s = re.sub(r"[\s\u200b\u200e\u200f]+", "", s)
    s = re.sub(r"\s*[-_—–]\s*(bilibili|哔哩哔哩|microsoft\s*edge|google\s*chrome|个人).*$", "", s)
    return s


def _title_similar(a: str, b: str) -> float:
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return 0.85
    # character bigram overlap for robust partial title match
    ga = {na[i:i + 2] for i in range(max(1, len(na) - 1))}
    gb = {nb[i:i + 2] for i in range(max(1, len(nb) - 1))}
    if not ga or not gb:
        return 0.0
    return 2.0 * len(ga & gb) / (len(ga) + len(gb))


def is_audio_playing_tab(title: str) -> bool:
    return any(k in (title or "") for k in ("音频正在播放", "正在播放", "Playing audio", "Is playing"))


def is_blank_new_tab_title(title: str) -> bool:
    t = (title or "").strip()
    if not t:
        return True
    return bool(re.fullmatch(
        r"(新建标签页|新标签页|无标题|new\s*tab|about:blank|blank)",
        t,
        re.I,
    ))


def find_browser_hwnd(preferred_pid: int | None = None) -> int:
    """Return the frontmost visible browser top-level window hwnd (preferring foreground)."""
    if _u32 is None:
        return 0
    try:
        from .focus_track import foreground_hwnd, window_hwnd_info, BROWSER_EXES as _BEX
        fh = foreground_hwnd()
        _, fex = window_hwnd_info(fh)
        if fh and fex.lower().removesuffix(".exe") in BROWSER_EXES:
            return fh
        # Otherwise look for visible browser windows in Z order
        hits = []

        @_u32.EnumWindows
        def _cb(hwnd, _):
            return True
    except Exception:
        pass
    # Simpler ctypes EnumWindows
    ENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    found = []

    @ENUMPROC
    def each(hwnd, _lp):
        if not _u32.IsWindowVisible(hwnd) or _u32.IsIconic(hwnd):
            return True
        # Get pid & exe stem via psutil-free approach: use native_win._exe_stem
        pid = wintypes.DWORD(0)
        _u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        try:
            from .native_win import _exe_stem
            exe = (_exe_stem(pid.value) or "").lower()
        except Exception:
            exe = ""
        if exe in BROWSER_EXES:
            n = _u32.GetWindowTextLengthW(hwnd)
            if n > 0:
                found.append(int(hwnd))
        return True

    try:
        _u32.EnumWindows(each, 0)
    except Exception:
        pass
    if found:
        return found[0]
    return 0


def box_top_cache(root) -> int:
    try:
        return int(root.CachedBoundingRectangle.top)
    except Exception:
        return 0


def read_browser_tabs(hwnd: int | None = None, timeout_s: float = 1.5) -> list[dict]:
    """Read top browser tabs via UIA (read-only). Returns list of
    {'index': 1-based position, 'title': str, 'is_selected': bool, 'is_playing': bool, 'el': UIA element?}.
    Never clicks or selects anything.
    """
    if _u32 is None:
        return []
    if not hwnd:
        hwnd = find_browser_hwnd()
    if not hwnd:
        return []

    result: list[dict] = []
    try:
        from .uia_win import _uia_setup
        auto, U = _uia_setup()
        with auto.UIAutomationInitializerInThread():
            win = auto.ControlFromHandle(hwnd)
            if win is None:
                return []
            iu = U._AutomationClient.instance().IUIAutomation
            req = iu.CreateCacheRequest()
            # Name=30005, ControlType=30003, BoundingRect=30001, IsOffscreen=30022
            for prop in (30005, 30003, 30001, 30022):
                req.AddProperty(prop)
            req.TreeScope = 7
            req.TreeFilter = iu.CreateAndCondition(
                iu.RawViewCondition, iu.CreatePropertyCondition(30003, 50019)  # TabItem
            )
            root = win.Element.BuildUpdatedCache(req)
            if root is None:
                return []
            # Walk descendants recursively via cached FindAll or stack of GetCachedChildren
            stack = [root]
            items = []
            seen_titles_pos = set()
            visited = 0
            while stack and visited < 400:
                cur = stack.pop()
                visited += 1
                try:
                    ct = cur.CachedControlType
                    r = cur.CachedBoundingRectangle
                except Exception:
                    continue
                if ct == 50019 and r.right > r.left and r.bottom > r.top:
                    # Tab strip is near top of window (within window.top..window.top+140)
                    if abs(r.top - box_top_cache(root)) <= 150 and r.top < 260:
                        name = (cur.CachedName or "").strip()
                        key = (int(r.left // 5), name)
                        if key not in seen_titles_pos:
                            seen_titles_pos.add(key)
                            is_sel = False
                            try:
                                # UIA pattern id 10010 = SelectionItemPattern; try via uiautomation Control wrapper first
                                _cwrap = auto.Control.CreateControlFromElement(cur)
                                sp = _cwrap.GetSelectionItemPattern() if hasattr(_cwrap, 'GetSelectionItemPattern') else None
                                if sp is not None:
                                    is_sel = bool(getattr(sp, 'IsSelected', False) or getattr(sp, 'CurrentIsSelected', False))
                            except Exception:
                                pass
                            items.append((r.left, name, is_sel))
                    continue  # tabs have no sub-tabs
                try:
                    kids = cur.GetCachedChildren()
                except Exception:
                    kids = None
                if kids is not None:
                    for i in range(kids.Length - 1, -1, -1):
                        try:
                            stack.append(kids.GetElement(i))
                        except Exception:
                            pass
            items.sort(key=lambda t: t[0])
            for idx, (_, name, sel) in enumerate(items, start=1):
                result.append({
                    "index": idx,
                    "title": name,
                    "is_selected": sel,
                    "is_playing": is_audio_playing_tab(name),
                })
    except Exception:
        return []
    return result


def snapshot_signature(tabs: list[dict]) -> tuple:
    """Order-preserving tuple of normalized tab titles (to diff new tabs)."""
    return tuple(_norm(t.get("title") or "") for t in tabs)


def diff_new_tabs(before: list[dict], after: list[dict]) -> list[dict]:
    """Return entries from `after` that are genuinely NEW tabs (by position/count or unmatched title)."""
    if not before and not after:
        return []
    # Primary reliable signal: after has MORE tabs than before
    out = []
    if len(after) > len(before):
        # Try to align which indices were newly inserted by comparing titles sequentially
        b_titles = [_norm(t.get("title") or "") for t in before]
        a_titles = [_norm(t.get("title") or "") for t in after]
        # Classic LCS-ish greedy alignment
        bi = 0
        for ai, at in enumerate(a_titles):
            if bi < len(b_titles) and at and at == b_titles[bi]:
                bi += 1
            else:
                # If titles shifted or blank URL title that later loads, also check similar
                out.append(after[ai])
    else:
        # Same count (or fewer): check for a title that wasn't present before and isn't blank
        for t in after:
            title = t.get("title") or ""
            if is_blank_new_tab_title(title):
                continue
            if not any(_title_similar(title, b.get("title") or "") >= 0.6 for b in before):
                out.append(t)
    return [t for t in out if not is_blank_new_tab_title(t.get("title") or "")]


def task_is_media_or_link_open(task_text: str) -> bool:
    """True when user's task is about playing/opening a video/page/link (not just typing text)."""
    if not task_text:
        return False
    t = task_text
    if "【用户指令】" in t:
        # use the inner instruction segment, avoid matching hint text
        t = t.rsplit("【用户指令】", 1)[-1]
    t = re.split(r"【(?:鼠标视觉操控|十字锚点|自我检查|通用色卡|色卡打开|切窗口|简单操作|看屏幕)", t)[0]
    return bool(re.search(r"(播放|视频|打开|点开|观看|看一?下|动态|主页|文章|详情|链接|专栏)", t))


def _send_keys_tagged(events: list[tuple[int, bool]]) -> None:
    """Send keyboard events via SendInput with OUR_TAG so UserInputMonitor ignores them."""
    from ..act.windows import INPUT, _key_input, KEYEVENTF_KEYUP
    arr = (INPUT * len(events))()
    for i, (vk, up) in enumerate(events):
        arr[i] = _key_input(vk, 0, KEYEVENTF_KEYUP if up else 0)
    if len(events):
        _u32.SendInput(len(events), arr, ctypes.sizeof(INPUT))


def switch_to_tab_index(hwnd: int, index_1based: int, total_tabs: int) -> bool:
    """Switch to tab N using Win32 Ctrl+N keyboard shortcut (1..9) or Ctrl+Tab fallback.
    Only called by the planner loop to correct a mistaken navigation, never moves mouse.
    """
    if _u32 is None or not hwnd:
        return False
    try:
        from .native_win import _force_foreground
        _force_foreground(hwnd)
        time.sleep(0.12)
        # Bring keys via keybd_event (Ctrl down, '1'..'9' press, Ctrl up)
        VK_CONTROL = 0x11
        if 1 <= index_1based <= 9:
            vk = 0x30 + index_1based
            _send_keys_tagged([(VK_CONTROL, False), (vk, False), (vk, True), (VK_CONTROL, True)])
            time.sleep(0.15)
            return True
        # For >=10, Ctrl+Tab cycling from current position: read current selected index first
        tabs = read_browser_tabs(hwnd)
        cur = 1
        for t in tabs:
            if t.get("is_selected"):
                cur = t["index"]
                break
        steps = (index_1based - cur) % max(1, total_tabs)
        for _ in range(min(steps, 15)):
            _send_keys_tagged([(VK_CONTROL, False), (0x09, False), (0x09, True), (VK_CONTROL, True)])
            time.sleep(0.06)
        return True
    except Exception:
        return False

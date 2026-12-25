"""Browser tab lifecycle helpers (universal, app-agnostic within browsers).

Handles user-intent-driven tab closing and duplicate-navigation prevention:
  - `user_allows_tab_close(text)`: True ONLY when the user explicitly asks to close
    a TAB / video / current page (never bare window/app close, never Office docs).
  - `execute_close_tab_intent(text, dry_run=False)`: deterministic local close for
    close-tab tasks. Finds target tab:
      * If user says "关掉正在播放的视频 / 重复的": closes duplicate tabs or the
        playing video tab — NEVER closes an entire browser window, NEVER touches Office.
      * Otherwise closes the ACTIVE browser tab via Ctrl+W sent directly to browser.
  - URL / navigation deduplication helpers used by loop.py.
"""

from __future__ import annotations

import ctypes
import re
import time

_u32 = ctypes.WinDLL("user32", use_last_error=True)

# Explicit close-tab intent patterns (must mention 标签 / 标签页 / 视频 / 这一页 / 当前页 / 页面 / 重复的视频)
_CLOSE_TAB_PAT = re.compile(r"(标签页|标签|tab|正在.{0,4}视频|视频|页面|这一页|当前页)", re.I)
_CLOSE_VERB_PAT = re.compile(r"(关掉|关闭|删掉|删除|叉掉|点掉|关了|关了它|关一下|关了吧|关\b|×)", re.I)


def _latest_user_seg(text: str) -> str:
    t = str(text or "")
    m_cur = re.findall(r"^【(?:用户当前最新指令|本轮唯一有效任务指令)】\s*([^\n]+)", t, re.M)
    if m_cur:
        return m_cur[-1].strip()
    m_once = re.findall(r"【用户本次唯一指令】\s*([^\n]+)", t)
    if m_once:
        return m_once[-1].strip()
    segs = re.findall(r"(?:用户的新指令[^：:\n]*|用户纠正|用户本次说)[：:]\s*([^\n]+)", t)
    if segs:
        t = segs[-1]
    elif "【用户指令】" in t:
        t = t.rsplit("【用户指令】", 1)[-1]
    return re.split(r"【(?:鼠标视觉操控|十字锚点|自我检查|通用色卡|色卡打开|切窗口|简单操作|网页链接|看屏幕|自然回应|极速)", t)[0].strip()


def user_allows_tab_close(text: str) -> bool:
    """True ONLY when user's LATEST instruction explicitly asks to close a tab/video/page."""
    t = _latest_user_seg(text)
    if not t:
        return False
    if re.search(r"(不用关|别关|不要关|不许关)", t):
        return False
    # Never treat closing whole app / window / Office doc as tab-close
    if re.search(r"(关闭整个|关掉整个|关闭窗口|关掉窗口|关闭软件|关闭应用|关掉软件|关闭文档|关掉PPT|关闭PPT|退出)", t):
        return False
    # Must have BOTH close verb AND tab/page/video noun
    return bool(_CLOSE_VERB_PAT.search(t) and _CLOSE_TAB_PAT.search(t))


def is_pure_tab_close_task(text: str) -> bool:
    """True when the user's latest instruction is ONLY about closing tab(s) (no open/play/type goal)."""
    if not user_allows_tab_close(text):
        return False
    t = _latest_user_seg(text)
    # If it asks to ALSO open/play/navigate new things in the same breath, let planner handle after close
    if re.search(r"(打开|播放|搜索|输入|新建)", t) and not re.search(r"(正在播放|刚才播放|重复.{0,4}播放)", t):
        return False
    return True


def _send_ctrl_w_to_foreground() -> bool:
    """Send Ctrl+W via keybd_event (with OUR_TAG dwExtraInfo via SendInput? keybd_event has no extra info,
    so foreground window must be browser and no held keys; caller verifies foreground is browser first)."""
    from .tab_tracker import _send_keys_tagged
    _send_keys_tagged([(0x11, False), (0x57, False), (0x57, True), (0x11, True)])
    return True


def execute_close_tab_intent(text: str, dry_run: bool = False) -> str:
    """Execute a user-authorized tab close deterministically and safely."""
    from .tab_tracker import find_browser_hwnd, read_browser_tabs, switch_to_tab_index, BROWSER_EXES
    from .focus_track import foreground_hwnd, window_hwnd_info
    from .native_win import _force_foreground

    t = str(text or "")
    fg = foreground_hwnd()
    _, fg_exe = window_hwnd_info(fg)
    is_browser_fg = fg_exe.lower().removesuffix(".exe") in BROWSER_EXES
    bh = fg if is_browser_fg else find_browser_hwnd()
    if not bh:
        return "未找到浏览器窗口，无法执行关闭标签页"

    tabs = read_browser_tabs(bh)
    if not tabs:
        return "未读取到浏览器标签列表（请确认浏览器未被最小化且在前台）"

    # Target selection:
    # 1. If user mentions "正在播放" / "重复" (close playing or duplicate video tabs)
    want_playing = bool(re.search(r"(正在播放|在放|响着|有声|放声音|播放的视频)", t))
    dup_close = bool(re.search(r"(重复|多余)", t))

    # Group tabs by normalized core title (strip _哔哩哔哩_bilibili, - 音频正在播放 etc.)
    def core_title(s: str) -> str:
        s = (s or "").strip()
        s = re.sub(r"\s*[-_—–]\s*音频正在播放", "", s)
        s = re.sub(r"[-_]\s*bilibili.*$", "", s, flags=re.I)
        s = re.sub(r"\s+和另外\s*\d+\s*个页面.*$", "", s)
        return s[:24].strip()

    to_close_indices: list[int] = []
    if dup_close:
        # Find groups of identical/same-video tabs and close duplicates (keep the FIRST non-playing or selected one)
        seen = {}
        for tb in tabs:
            k = core_title(tb["title"])
            if len(k) < 4 or k.startswith("http"):
                continue
            if k in seen:
                # keep one (prefer keeping one that is currently selected or playing, close the extra)
                prev_tb = seen[k]
                if prev_tb.get("is_selected") or prev_tb.get("is_playing"):
                    to_close_indices.append(tb["index"])  # close new duplicate
                else:
                    to_close_indices.append(prev_tb["index"])  # close earlier unselected dup
                    seen[k] = tb
            else:
                seen[k] = tb
        if not to_close_indices and want_playing:
            # Fallback: close playing tabs except selected one if multiple playing
            playing = [x for x in tabs if x.get("is_playing")]
            for p in playing[1:]:
                to_close_indices.append(p["index"])
    elif want_playing:
        playing = [x for x in tabs if x.get("is_playing")]
        if playing:
            to_close_indices = [playing[-1]["index"]]  # close one playing tab (typically the most recent dup)
    if not to_close_indices:
        # Default: close currently selected (active) tab
        sel = next((x for x in tabs if x.get("is_selected")), tabs[-1])
        to_close_indices = [sel["index"]]

    # Safety guard: NEVER close non-browser windows or all tabs of an app (only close at most 3 duplicate tabs)
    to_close_indices = sorted(set(to_close_indices), reverse=True)[:4]  # close higher indices first so positions don't shift
    closed_titles = []
    if dry_run:
        return f"dry run: would close tab indices {to_close_indices} in browser hwnd={bh}"

    for idx in to_close_indices:
        cur_tabs = read_browser_tabs(bh)
        if len(cur_tabs) <= 1:
            break  # never close the last tab (would close whole browser window!)
        match = next((x for x in cur_tabs if x["index"] == idx), None)
        if match:
            closed_titles.append(match["title"][:40])
        if not match or not match.get("is_selected"):
            # Switch to that tab by index, then Ctrl+W
            switch_to_tab_index(bh, idx, len(cur_tabs))
            time.sleep(0.25)
        else:
            _force_foreground(bh)
            time.sleep(0.08)
        # Double-check foreground is still our browser before sending Ctrl+W
        _fg_now = foreground_hwnd()
        _, _ex_now = window_hwnd_info(_fg_now)
        if _ex_now.lower().removesuffix(".exe") not in BROWSER_EXES:
            return f"前台已不是浏览器窗口，安全起见不发送 Ctrl+W（已处理: {closed_titles}）"
        _send_ctrl_w_to_foreground()
        time.sleep(0.35)

    after_tabs = read_browser_tabs(bh)
    return (
        f"已按你的要求关闭标签页：{'; '.join(closed_titles) or '(当前标签)'}。"
        f"浏览器剩余 {len(after_tabs)} 个标签页（当前前台窗口标题请核对截图）。"
    )


def normalize_url_key(text: str) -> str:
    """Normalize a typed/opened URL for duplicate detection (strips protocol, trailing slash, query noise)."""
    t = (text or "").strip().strip('"').lower()
    t = re.sub(r"^https?://", "", t)
    t = t.split("#", 1)[0]
    t = t.rstrip("/")
    return t


def domain_root_key(url: str) -> str:
    """Root domain without sub-path (e.g. www.bilibili.com, t.bilibili.com -> t.bilibili.com)."""
    k = normalize_url_key(url)
    return k.split("/", 1)[0]

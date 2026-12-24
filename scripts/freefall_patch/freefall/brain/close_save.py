"""Safe document-app closing with explicit user-consent save prompts.

Rule (set by user): Closing document apps (Office, WPS, Notepad, etc.) IS allowed,
but whenever Windows pops a "是否保存 / Save changes" dialog, NEVER click Save or
Don't Save on our own — ask the user first, and only click after they answer 是/否.

Pure Win32 + UIA read-only detection; clicking happens ONLY inside `click_save_choice`
when called after the user's explicit reply.
"""

from __future__ import annotations

import ctypes
import re
import sys
import time
from ctypes import wintypes

_user32 = ctypes.windll.user32 if sys.platform == "win32" else None

SAVE_WORDS = ("是否保存", "保存更改", "尚未保存", "未保存", "save changes", "want to save", "do you want to save")


def _visible_windows() -> list[tuple[int, str]]:
    out = []
    if _user32 is None:
        return out
    CMP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @CMP
    def cb(h, _lp):
        if _user32.IsWindowVisible(h) and _user32.GetWindowTextLengthW(h) > 0:
            buf = ctypes.create_unicode_buffer(256)
            _user32.GetWindowTextW(h, buf, 256)
            out.append((int(h), buf.value))
        return True

    _user32.EnumWindows(cb, 0)
    return out


def find_save_prompt_dialog() -> int | None:
    """Return hwnd of a modal 'save changes?' dialog currently on screen, or None."""
    for h, t in _visible_windows():
        tl = t.lower()
        if any(w in tl for w in SAVE_WORDS):
            return h
    # Office 365 sometimes titles dialog "演示文稿1" or "Microsoft PowerPoint" — check via child button text only
    # when the dialog is small/modal popup and owned by Office process, avoid matching the main PowerPoint window!
    CMP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    candidates = []
    @CMP
    def cb(hwnd, _lp):
        if _user32.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(64)
            _user32.GetClassNameW(hwnd, cls, 64)
            if cls.value == "#32770":  # standard dialog class
                r = wintypes.RECT()
                _user32.GetWindowRect(hwnd, ctypes.byref(r))
                w, hh = r.right - r.left, r.bottom - r.top
                if 200 <= w <= 900 and 100 <= hh <= 600:
                    candidates.append(int(hwnd))
        return True

    _user32.EnumWindows(cb, 0)
    for h in candidates:
        names = _button_names_under(h)
        joined = " ".join(names)
        has_save = any(k in joined for k in ("保存", "Save", "是(&Y)", "Yes"))
        has_dont = any(k in joined for k in ("不保存", "Don't Save", "否(&N)", "No"))
        if has_save and has_dont:
            return h
    return None


def _button_names_under(hwnd: int) -> list[str]:
    names: list[str] = []
    CMP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @CMP
    def cb(h, _lp):
        if _user32.IsWindowVisible(h):
            cls = ctypes.create_unicode_buffer(64)
            _user32.GetClassNameW(h, cls, 64)
            if cls.value == "Button":
                buf = ctypes.create_unicode_buffer(128)
                _user32.GetWindowTextW(h, buf, 128)
                names.append(buf.value)
        return True

    _user32.EnumWindows(CMP, 0)  # EnumWindows only top-level -> walk children via EnumChildWindows below
    return names


def _children_buttons(hwnd: int) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    CMP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    @CMP
    def cb(h, _lp):
        cls = ctypes.create_unicode_buffer(64)
        _user32.GetClassNameW(h, cls, 64)
        if cls.value == "Button":
            buf = ctypes.create_unicode_buffer(128)
            _user32.GetWindowTextW(h, buf, 128)
            out.append((int(h), buf.value))
        return True

    _user32.EnumChildWindows(hwnd, cb, 0)
    return out


def _button_labels(hwnd: int) -> list[str]:
    # Use UIA if child buttons are custom-drawn (Office XAML dialogs don't expose standard Button class)
    try:
        from .uia_win import _uia_setup
        auto, _ = _uia_setup()
        labels: list[str] = []
        with auto.UIAutomationInitializerInThread():
            root_c = auto.ControlFromHandle(hwnd)
            if root_c is None:
                return []
            cond = root_c.CreatePropertyCondition(30003, 50000)  # ControlType Button
            btns = root_c.FindAll(2, cond)  # TreeScope_Descendants = 2
            for i in range(min(btns.Length, 30)):
                try:
                    labels.append(btns.GetElement(i).Name or "")
                except Exception:
                    pass
        return labels
    except Exception:
        return [t for (_h, t) in _children_buttons(hwnd)]


def find_save_prompt_dialog_v2() -> int | None:
    """Detect a save-changes dialog (including Office custom dialogs) without touching main windows."""
    for h, t in _visible_windows():
        tl = t.lower()
        if any(w in tl for w in SAVE_WORDS):
            return h
    CMP = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    dlgs: list[int] = []

    @CMP
    def cb(hwnd, _lp):
        if _user32.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(64)
            _user32.GetClassNameW(hwnd, cls, 64)
            if cls.value == "#32770":
                r = wintypes.RECT()
                _user32.GetWindowRect(hwnd, ctypes.byref(r))
                if 220 <= (r.right - r.left) <= 900 and 100 <= (r.bottom - r.top) <= 600:
                    dlgs.append(int(hwnd))
        return True

    _user32.EnumWindows(cb, 0)
    for h in dlgs:
        labs = " ".join(_button_labels(h))
        has_save = any(k in labs for k in ("保存", "Save", "是(&Y)"))
        has_dont = any(k in labs for k in ("不保存", "Don't Save", "否(&N)"))
        if has_save and has_dont:
            return h
    return None


def _close_target_hwnd(target: str) -> int | None:
    if sys.platform != "win32":
        return None
    t = (target or "").strip().lower()
    if t in ("", "current", "当前", "这个窗口"):
        h = int(_user32.GetForegroundWindow() or 0)
        return h or None
    try:
        from .native_win import _find_window
        found = _find_window(t)
        return int(found["hwnd"]) if found else None
    except Exception:
        return None


def close_app_with_save_guard(target: str) -> str:
    """Close target via WM_CLOSE (graceful). NEVER click save prompts ourselves.
    Returns a clear string telling the planner to ask the user and stop."""
    hwnd_before = _close_target_hwnd(target)
    if hwnd_before is None:
        # Use existing close_window for resolution & error text
        from .native_win import close_window
        return close_window(target)

    # Post WM_CLOSE to the main window
    _user32.PostMessageW(hwnd_before, 0x0010, 0, 0)  # WM_CLOSE
    # Poll up to 3s for save prompt or window disappearing
    deadline = time.monotonic() + 3.0
    saw_prompt = None
    while time.monotonic() < deadline:
        time.sleep(0.2)
        dlg = find_save_prompt_dialog_v2()
        if dlg:
            saw_prompt = dlg
            break
        if not _user32.IsWindow(hwnd_before):
            return "目标窗口已正常关闭（没有弹出保存询问，任务已完成）。"

    if saw_prompt:
        # Do NOT click anything. Ask user!
        return (
            "SAVE_PROMPT_PENDING: 窗口弹出了「是否保存更改」的确认框。按照用户规则，绝不能擅自点击保存或不保存！"
            "请立即单独写一行 say \"文档有未保存的更改，要保存吗？请按住 Ctrl 回答保存或不保存\"（后面绝对不要再写 done 或任何点击命令），"
            "然后等用户回答「保存」或「不保存」后再继续。"
        )

    # Window still open after 3s without a save prompt: maybe busy closing or another dialog
    return (
        "窗口收到关闭命令后 3 秒内尚未完全退出且未检测到标准保存框。"
        "请看当前屏幕截图判断：如果弹出的是保存/另存为确认对话框，请用 say 单独一行询问用户要不要保存并停下等待；"
        "如果只是软件还在正常关闭，请稍等后再看屏幕，不要强制杀进程。"
    )


def click_save_choice(save: bool) -> str:
    """Called ONLY after user explicitly replied yes/no to the save prompt."""
    if sys.platform != "win32":
        raise RuntimeError("仅支持 Windows")
    dlg = find_save_prompt_dialog_v2()
    if dlg is None:
        raise RuntimeError("当前屏幕上没有找到「是否保存」对话框（可能已经被你手动处理或窗口已关闭）")
    # Click via UIAutomation invoke on matching button; fallback SendMessage BM_CLICK
    want_keys = ("保存", "Save", "是(&Y)") if save else ("不保存", "Don't Save", "否(&N)")
    # Avoid matching "不保存" when looking for "保存" -> exact filter!
    clicked_name = None
    try:
        from .uia_win import _uia_setup
        auto, _ = _uia_setup()
        with auto.UIAutomationInitializerInThread():
            root_c = auto.ControlFromHandle(dlg)
            cond = root_c.CreatePropertyCondition(30003, 50000)
            btns = root_c.FindAll(2, cond)
            matches = []
            for i in range(min(btns.Length, 40)):
                b = btns.GetElement(i)
                try:
                    nm = (b.Name or "").strip()
                except Exception:
                    continue
                if not save and ("不保存" in nm or "Don't Save" in nm):
                    matches.append((b, nm))
                elif save and (("保存" in nm and "不保存" not in nm and "另存" not in nm) or nm.startswith("Save")):
                    matches.append((b, nm))
                elif nm in ("是(&Y)", "是", "Yes"):
                    matches.append((b, nm))
            if matches:
                b, clicked_name = matches[0]
                # Click centre physically (works for both Win32 & XAML buttons, bring dialog to front first)
                r = b.BoundingRectangle
                cx, cy = (r.left + r.right) // 2, (r.top + r.bottom) // 2
                _user32.SetForegroundWindow(dlg)
                time.sleep(0.08)
                _user32.SetCursorPos(cx, cy)
                _user32.mouse_event(0x0002, 0, 0, 0, 0)  # LEFTDOWN
                time.sleep(0.04)
                _user32.mouse_event(0x0004, 0, 0, 0, 0)  # LEFTUP
                time.sleep(0.4)
    except Exception:
        pass

    if clicked_name is None:
        # Fallback keyboard: Alt+F/S for save or 'n' for don't save? Safer: press Left/Right? Never guess blind.
        # Use keyboard shortcut on dialog: Alt+F in Chinese Office? Better: SendMessage to Button class child.
        kids = _children_buttons(dlg)
        for bh, t in kids:
            ok = (not save and ("不保存" in t or "Don't Save" in t)) or (
                save and "保存" in t and "不保存" not in t and "另存" not in t
            )
            if ok:
                _user32.SendMessageW(bh, 0x00F5, 0, 0)  # BM_CLICK
                clicked_name = t
                break
    if clicked_name is None:
        raise RuntimeError("没能自动点到保存/不保存按钮，请手动点一下屏幕上的弹窗按钮")
    return f"已按你的选择点击了「{clicked_name}」按钮，文档窗口已按要求处理。"


def is_save_prompt_on_screen() -> bool:
    return find_save_prompt_dialog_v2() is not None


_SAVE_YES_PAT = re.compile(r"^(?:保存|要保存|保存吧|点保存|保存一下|存一下|存吧|是|是的|对|好|好的|行|点保存吧|保存更改)[。.!！\s]*$")
_SAVE_NO_PAT = re.compile(r"^(?:不保存|不要保存|不存|别存|别保存|不用保存|不存了|否|不用存|点不保存|不保存吧|不要)[。.!！\s]*$")


def try_handle_save_reply(text: str, daemon) -> bool:
    """If a save-changes dialog is on screen AND user replied an explicit save/don't-save short answer,
    click it locally right now and return True. Returns False otherwise (normal command routing)."""
    t = (text or "").strip()
    if not t or len(t) > 12:
        return False
    is_yes = bool(_SAVE_YES_PAT.match(t))
    is_no = bool(_SAVE_NO_PAT.match(t))
    if not (is_yes or is_no):
        return False
    # Must have a real save dialog on screen right now (avoid hijacking unrelated "是" in normal chat!)
    try:
        if not is_save_prompt_on_screen():
            return False
    except Exception:
        return False
    # If a task is running, pause/stop it first so it doesn't keep clicking while we answer
    if daemon is not None and getattr(daemon, "_task_active", lambda: False)():
        try:
            daemon.stop_current("user answering save prompt")
        except Exception:
            pass
    try:
        msg = click_save_choice(save=is_yes)
        try:
            daemon._terminal("done", msg[:40])
        except Exception:
            pass
    except Exception as exc:
        try:
            daemon._terminal("error", f"点保存按钮失败：{str(exc)[:24]}")
        except Exception:
            pass
    daemon._awaiting_save_answer = False
    return True

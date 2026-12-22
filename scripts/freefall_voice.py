#!/usr/bin/env python3
"""Freefall 语音触发器（Windows，纯标准库）：全局按住说话 + 全双工插话/叫停 + 信息胶囊。

按住右 Ctrl -> 屏幕底部弹胶囊并「滴」一声 -> 说话 -> 松开：
  DeepSeek ASR 转文字 -> Freefall 整屏执行（background 随松手继续跑）。
执行期间再按住右 Ctrl 可插话：
  - 说「停 / 停止 / 取消 / 算了 / stop …」：立刻叫停当前任务；
  - 说其他任何内容：打断当前任务，把它作为「更新要求」结合当前屏幕重新规划继续做。
用户一动鼠标/键盘，正在跑的全屏任务立即停止让位；之后说「继续」可接着做。

胶囊显示：状态点+阶段（正在听/识别中/思考中/执行中/已完成/已停止/出错）+ 计时；
「你」= 你的话；「AI」= 模型说的话（say/done）；「▸」= 当前动作与步数。

用法：
  pythonw freefall_voice.py                       常驻（默认整屏全局）
  pythonw freefall_voice.py --private-foreground  只操作说话时在前台的应用
  pythonw freefall_voice.py --app notepad         固定只操作某个应用
  python  freefall_voice.py --once a.wav          用 WAV 走一遍（测试）
  python  freefall_voice.py --once a.wav --no-act 只转写不执行
"""

from __future__ import annotations

import argparse
import base64
import ctypes
import ctypes.wintypes as wt
import io
import json
import math
import os
import pathlib
import queue
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import wave

HOME = pathlib.Path.home()
KEY_CONFIG = HOME / ".zcode" / "tools" / "deepseek-search-mcp" / "config.json"
START_BRAIN = HOME / ".zcode" / "tools" / "freefall-mcp" / "start_freefall_brain.py"
CLIENT = pathlib.Path(r"C:\Program Files\Freefall\bin\freefall-windows.exe")
FREEFALL_PYTHON = pathlib.Path(r"C:\Program Files\Freefall\brain\python\python.exe")
RUNS_DIR = HOME / ".freefall" / "voice-runs"
CONTROL = HOME / ".freefall" / "control-8765.json"
LOG = HOME / ".freefall" / "voice-trigger.log"
ASR_URL = "https://api.deepseek.com/v1/tools/asr"

RATE = 16000
MAX_SECONDS = 60.0
MIN_SECONDS = 0.35
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

VK_KEYS = {"RCONTROL": 0xA3, "LCONTROL": 0xA2, "F9": 0x78, "F10": 0x79}
HOTKEY_NAME = os.environ.get("FREEFALL_PTT_KEY", "RCONTROL").upper()
HOTKEY_VK = VK_KEYS.get(HOTKEY_NAME, VK_KEYS["RCONTROL"])

PRIVATE_FOREGROUND = os.environ.get("FREEFALL_PTT_MODE", "global").lower() in ("foreground", "private")
FIXED_APP: str | None = None
NO_ACT = False
ALLOW_INJECTED = False

# Foreground processes that are not a good Private-mode target: fall back to
# the whole screen for these instead.
SKIP_AS_TARGET = {"explorer", "applicationframehost", "python", "pythonw", "freefall-windows"}
# Foreground apps that must not be voice-driven in Private mode (e.g. ZCode's
# Electron shell); global whole-screen mode is unaffected.
DENY_AS_TARGET = {"electron"}

# Stop words (mirrors Freefall's audio/utterance.py plus a few spoken extras).
CHINESE_STOP = [
    "停", "停止", "停下", "停一下", "停住", "暂停", "取消", "取消任务", "停止任务",
    "算了", "别做了", "不要做了", "别动了", "别动", "打住", "停手", "不用了",
    "等等", "等一下", "先停一下", "先停下", "先停", "别干了", "不做了", "不了",
]
EN_STOP = [
    "stop", "stop it", "stop now", "stop that", "cancel", "cancel that", "cancel it",
    "abort", "halt", "never mind", "nevermind", "freeze",
]


def _compact(text: str) -> str:
    return re.sub(r"[\s,，。.!！?？、~～]+", "", text.lower())


STOP_COMPACT = {_compact(w) for w in CHINESE_STOP + EN_STOP}
CONTINUE_COMPACT = {
    _compact(w) for w in ("继续", "接着", "接着做", "继续做", "继续吧", "继续干", "接着干",
                          "继续任务", "continue", "resume", "go on", "keep going")
}
CANCEL_COMPACT = {
    _compact(w) for w in ("取消", "取消任务", "算了", "不用了", "不做了", "别做了", "不要做了",
                          "不要了", "放弃", "cancel", "cancel that", "cancel it", "abort",
                          "nevermind", "never mind")
}


def is_stop_request(text: str) -> bool:
    s = _compact(text)
    if not s:
        return False
    for p in ("hey", "ok", "okay", "please", "嘿", "喂", "请", "麻烦", "助手", "小助手"):
        if s.startswith(p) and len(s) > len(p):
            s = s[len(p):]
    if s in STOP_COMPACT:
        return True
    s = re.sub(r"^(?:你先|给我|快|先)", "", s)
    s = re.sub(r"(?:吧|啊|了|呀|哦|嘛|呢)+$", "", s)
    return s in STOP_COMPACT


def is_continue_request(text: str) -> bool:
    s = _compact(text)
    for p in ("嘿", "喂", "请", "麻烦", "你", "快"):
        if s.startswith(p) and len(s) > len(p):
            s = s[len(p):]
    s = re.sub(r"(?:吧|啊|了|呀|哦|嘛|呢)+$", "", s)
    return s in CONTINUE_COMPACT


def is_cancel_request(text: str) -> bool:
    s = _compact(text)
    for p in ("嘿", "喂", "请", "麻烦", "你"):
        if s.startswith(p) and len(s) > len(p):
            s = s[len(p):]
    if s in CANCEL_COMPACT:
        return True
    s = re.sub(r"(?:吧|啊|了|呀|哦|嘛|呢)+$", "", s)
    return s in CANCEL_COMPACT


# --------------------------------------------------------------------------- win32 bindings

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

WH_KEYBOARD_LL = 13
WH_MOUSE_LL = 14
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x0100, 0x0101, 0x0104, 0x0105
LLKHF_INJECTED = 0x10
LLMHF_INJECTED = 0x01
OUR_TAG = 0x05C7D1FE  # Freefall's SendInput dwExtraInfo fingerprint (freefall._win32.OUR_TAG)
MAX_LIVE_SECONDS = 180.0  # watchdog: stop a runaway whole-screen live task
ASR_SILENCE_MS = int(os.environ.get("FREEFALL_ASR_SILENCE_MS", "5000"))  # server VAD endpoint pause
CONTEXT_TTL = float(os.environ.get("FREEFALL_CONTEXT_TTL", "300"))  # short-term memory window (seconds)
TASK_HISTORY_MAX = int(os.environ.get("FREEFALL_TASK_HISTORY_MAX", "20"))  # keep last N completed tasks
RE_CORRECTION = re.compile(
    r"不对|错了|不是|别|不要|不用|重来|重新|改|纠正|应该是|我是说|刚才|上一条|上一个|你搞|你怎么|不是让")
CAPSULE_RECT = [0, 0, 0, 0]  # screen rect of the HUD; clicks inside it are UI, not "user takeover"


def _in_capsule(x: int, y: int) -> bool:
    r = CAPSULE_RECT
    return r[2] > r[0] and r[0] <= x <= r[2] and r[1] <= y <= r[3]

# Documented Win32 values. A release path must ONLY ever send *_UP flags;
# a past bug sent the *_DOWN values here and left right/middle buttons stuck.
KEYEVENTF_KEYUP = 0x0002
MOUSEEVENTF_LEFTDOWN = 0x0002   # never sent by this program
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008  # never sent by this program
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020  # never sent by this program
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSE_UP_FLAGS = (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP, MOUSEEVENTF_MIDDLEUP)
MODIFIER_VKS = (0x10, 0xA0, 0xA1, 0x11, 0xA2, 0xA3, 0x12, 0xA4, 0xA5, 0x5B, 0x5C)
MOUSE_BUTTON_VKS = (0x01, 0x02, 0x04)
_TRACKED_VKS = MOUSE_BUTTON_VKS + MODIFIER_VKS


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, ctypes.c_void_p, wt.DWORD]
user32.SetWindowsHookExW.restype = ctypes.c_void_p
user32.CallNextHookEx.argtypes = [ctypes.c_void_p, ctypes.c_int, wt.WPARAM, wt.LPARAM]
user32.CallNextHookEx.restype = LRESULT
user32.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
user32.GetForegroundWindow.restype = ctypes.c_void_p
user32.GetParent.argtypes = [ctypes.c_void_p]
user32.GetParent.restype = ctypes.c_void_p
user32.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
user32.GetWindowLongW.restype = ctypes.c_long
user32.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
user32.SetWindowLongW.restype = ctypes.c_long
user32.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, wt.DWORD]
user32.SetWindowDisplayAffinity.restype = wt.BOOL
user32.SystemParametersInfoW.argtypes = [wt.UINT, wt.UINT, ctypes.c_void_p, wt.UINT]
user32.SystemParametersInfoW.restype = wt.BOOL
user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
user32.GetWindowThreadProcessId.restype = wt.DWORD
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), ctypes.c_void_p, wt.UINT, wt.UINT]
kernel32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wt.BOOL
kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = ctypes.c_void_p
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.LPCWSTR]
kernel32.CreateMutexW.restype = ctypes.c_void_p


# --------------------------------------------------------------------------- logging / feedback

def log(line: str) -> None:
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as fh:
            fh.write(f"[{stamp}] {line}\n")
    except OSError:
        pass
    if sys.stdout and sys.stdout.isatty():
        print(f"[{stamp}] {line}", flush=True)


def beep(freq: int, ms: int) -> None:
    try:
        import winsound

        winsound.Beep(freq, ms)
    except Exception:
        pass


def speak(text: str) -> None:
    """Read a short result aloud with the built-in Chinese voice."""
    text = " ".join(text.split())[:140]
    if not text:
        return
    safe = text.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "try { $s.SelectVoice('Microsoft Huihui Desktop') } catch {}; "
        f"$s.Speak('{safe}')"
    )
    encoded = base64.b64encode(ps.encode("utf-16le")).decode("ascii")
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-EncodedCommand", encoded],
            capture_output=True,
            timeout=60,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:
        pass


# --------------------------------------------------------------------------- status capsule (rich HUD)

def _round_rect_pts(w: float, h: float, inset: float, r: float = 22.0) -> list[float]:
    """Rounded-rectangle outline points (arcs at the four corners)."""
    x0, y0, x1, y1 = inset, inset, w - inset, h - inset
    r = min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0)
    pts: list[float] = []
    corners = [
        (x0 + r, y0 + r, 180, 270), (x1 - r, y0 + r, 270, 360),
        (x1 - r, y1 - r, 0, 90), (x0 + r, y1 - r, 90, 180),
    ]
    for cx, cy, a0, a1 in corners:
        for i in range(7):
            a = math.radians(a0 + (a1 - a0) * i / 6)
            pts += [cx + r * math.cos(a), cy + r * math.sin(a)]
    return pts


def _round_rect_box_pts(box, r: float = 12.0) -> list[float]:
    """Rounded-rectangle outline points for an arbitrary (x0, y0, x1, y1) box."""
    x0, y0, x1, y1 = box
    r = min(r, (x1 - x0) / 2.0, (y1 - y0) / 2.0)
    pts: list[float] = []
    corners = [
        (x0 + r, y0 + r, 180, 270), (x1 - r, y0 + r, 270, 360),
        (x1 - r, y1 - r, 0, 90), (x0 + r, y1 - r, 90, 180),
    ]
    for cx, cy, a0, a1 in corners:
        for i in range(7):
            a = math.radians(a0 + (a1 - a0) * i / 6)
            pts += [cx + r * math.cos(a), cy + r * math.sin(a)]
    return pts


class Capsule:
    """Bottom-centre HUD card drawn with tkinter in its own thread.

    Collapsed (440x180): one-line live transcript, buttons 停止/继续 + 取消 and
    a drop-down chevron (▾). Clicking the chevron expands it upward into a
    440x560 floating panel that shows the full current utterance (wrapped)
    and the last 10 voice utterances (time + text). Never steals focus
    (WS_EX_NOACTIVATE); render(None) hides it."""

    W, H = 440, 180
    EXPANDED_H = 560
    SETTINGS_H = 300
    VOICE_PANEL_H = 500
    MEMORY_PANEL_H = 560
    MODEL_MENU_H = 230
    MODEL_PANEL_H = 470
    LIST_PANEL_H = 520
    ITEM_PANEL_H = 360
    BTN_H = 30
    ALPHA = 0.62
    ALPHA_SETTINGS = 0.78
    CHEV_BOX = (394, 6, 432, 46)
    PILL = "#1C1C1E"
    EDGE = "#3A3A3C"
    BG_KEY = "#010203"
    TEXT = "#F5F5F7"
    DIM = "#8E8E93"
    TRACK = "#A1A1A6"
    SEP = "#3A3A3C"
    STATES = {
        "listening": ("#FF453A", "正在听…"),
        "transcribing": ("#FF9F0A", "识别中…"),
        "thinking": ("#BF5AF2", "思考中…"),
        "running": ("#30D158", "执行中…"),
        "paused": ("#FFD60A", "已暂停"),
        "done": ("#30D158", "已完成"),
        "stopped": ("#8E8E93", "已停止"),
        "error": ("#FF453A", "出错了"),
    }

    def __init__(self) -> None:
        self._q: "queue.Queue[dict | None]" = queue.Queue()
        self._ready = threading.Event()
        self.on_action = None  # callable(action: "toggle"|"cancel"), set by the daemon
        # settings-panel callbacks, set by main()
        self.load_terms = None    # () -> list[str]
        self.save_terms = None    # (text) -> list[str]
        self.save_rules = None    # (text) -> int
        self.rule_count = None    # () -> int
        self.load_rules = None    # () -> list[str]
        self.edit_term = None     # (idx, text) -> list[str]
        self.delete_term = None   # (idx) -> list[str]
        self.edit_rule = None     # (idx, text) -> list[str]
        self.delete_rule = None   # (idx) -> list[str]
        self.load_voice_model = None   # () -> dict
        self.save_voice_model = None   # (dict) -> dict
        self.load_task_model = None    # () -> dict
        self.save_task_model = None    # (dict) -> dict
        self._mode = [0]
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(4)

    def settings_open(self) -> bool:
        return bool(self._mode[0])

    def render(self, snap: "dict | None") -> None:
        self._q.put(dict(snap) if snap is not None else None)

    def _run(self) -> None:
        try:
            import tkinter as tk
            from tkinter import font as tkfont
        except Exception:
            self._ready.set()
            return
        root = tk.Tk()
        root.withdraw()
        root.overrideredirect(True)
        root.configure(bg=self.BG_KEY)
        try:
            root.attributes("-topmost", True)
            root.attributes("-transparentcolor", self.BG_KEY)
            root.attributes("-alpha", self.ALPHA)
        except Exception:
            pass
        BOTTOM_GAP = 5  # logical px above the taskbar/work-area bottom edge

        def screen_layout() -> tuple[int, int]:
            """Current (x, bottom) in Tk's coordinate space. Recomputed on
            every call so unplugging a monitor / changing resolution / DPI
            scaling never leaves the HUD off-screen."""
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            x2 = (sw - self.W) // 2
            bottom2 = sh
            try:
                rc = wt.RECT()
                if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rc), 0) and rc.bottom > 0:
                    bottom2 = min(sh, int(rc.bottom))
            except Exception:
                pass
            return x2, max(self.H, bottom2 - BOTTOM_GAP)

        def geom_for(exp: bool):
            hh = self.EXPANDED_H if exp else self.H
            _x, bottom = screen_layout()
            return hh, max(0, bottom - hh)

        def hh_for_mode(m: int) -> int:
            if m == 1:
                return self.SETTINGS_H
            if m == 2:
                return self.VOICE_PANEL_H
            if m == 3:
                return self.MEMORY_PANEL_H
            if m == 6:
                return self.MODEL_MENU_H
            if m in (7, 8):
                return self.MODEL_PANEL_H
            if m in (9, 10):
                return self.LIST_PANEL_H
            if m in (11, 12):
                return self.ITEM_PANEL_H
            return self.EXPANDED_H if self._expanded[0] else self.H

        def apply_geom(hh_now: int) -> None:
            x_now, bottom_now = screen_layout()
            yy2 = max(0, bottom_now - hh_now)
            root.geometry(f"{self.W}x{hh_now}+{x_now}+{yy2}")
            CAPSULE_RECT[:] = [x_now, yy2, x_now + self.W, yy2 + hh_now]
            cv.configure(height=hh_now)
            try:
                root.attributes("-alpha", self.ALPHA_SETTINGS if self._mode[0] else self.ALPHA)
            except Exception:
                pass

        hh, yy = geom_for(False)
        x0, _b0 = screen_layout()
        root.geometry(f"{self.W}x{hh}+{x0}+{yy}")
        CAPSULE_RECT[:] = [x0, yy, x0 + self.W, yy + hh]
        cv = tk.Canvas(root, width=self.W, height=hh, bg=self.BG_KEY, highlightthickness=0, bd=0)
        cv.pack()
        root.update_idletasks()
        self._expanded = [False]
        self._mode = [0]  # 0 capsule, 1 settings, 2 terms, 3 rules, 6 model menu, 7/8 model pages
        self._toast = ""
        self._edit = None
        self._entries: dict = {}
        self._last_entry = None
        self._form: dict = {}
        self._list_kind = 0       # 0 voice terms, 1 memory rules
        self._list_scroll = 0
        self._list_sel = -1
        self._edit_idx = -1
        self._edit_kind = 0
        self._cv = cv

        def nbtn_boxes(hh_now: int):
            y0, y1 = hh_now - 38, hh_now - 8
            return (20, y0, 104, y1), (260, y0, 348, y1), (358, y0, 422, y1)  # gear, toggle, cancel

        OPT1_BOX = (18, 60, 422, 112)
        OPT2_BOX = (18, 120, 422, 172)
        OPT3_BOX = (18, 180, 422, 232)
        SET_CLOSE_BOX = (330, 258, 422, 290)
        MOPT1_BOX = (18, 60, 422, 112)
        MOPT2_BOX = (18, 120, 422, 172)
        M_BACK_BOX = (20, 192, 104, 222)
        PROTO_BOX = (20, 132, 420, 166)
        THK_OFF_BOX = (20, 304, 120, 336)
        THK_ON_BOX = (128, 304, 228, 336)
        ENTRY_YS = {"base_url": 76, "api_key": 192, "model": 248}
        LIST_EDIT_BOX = (122, 406, 212, 438)
        LIST_DEL_BOX = (228, 406, 318, 438)
        LIST_FIRST_TOP = 80
        LIST_ROW_H = 60
        LIST_VISIBLE = 5

        def page_boxes(hh_now: int):
            y0, y1 = hh_now - 38, hh_now - 8
            return (20, y0, 104, y1), (318, y0, 422, y1)  # back, save

        def editor_boxes(hh_now: int):
            y0, y1 = hh_now - 38, hh_now - 8
            return (20, y0, 104, y1), (154, y0, 286, y1), (318, y0, 422, y1)  # back, added, save

        hwnd = None
        prev_fg = [0]
        GWL_EXSTYLE, WS_EX_NOACTIVATE, WS_EX_TOOLWINDOW = -20, 0x08000000, 0x00000080

        def set_active(on: bool) -> None:
            if not hwnd:
                return
            try:
                ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
                ex = (ex & ~WS_EX_NOACTIVATE) if on else (ex | WS_EX_NOACTIVATE)
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex)
            except Exception:
                pass

        def ensure_edit():
            if self._edit is None:
                self._edit = tk.Text(
                    cv, font=tkfont.Font(family="Microsoft YaHei UI", size=10),
                    bg="#2C2C2E", fg=self.TEXT, insertbackground=self.TEXT,
                    relief="flat", bd=0, highlightthickness=1,
                    highlightbackground=self.EDGE, highlightcolor="#0A84FF",
                    wrap="char", undo=True, padx=8, pady=6)
            return self._edit

        def ensure_entry(name: str):
            en = self._entries.get(name)
            if en is None:
                en = tk.Entry(cv, font=tkfont.Font(family="Microsoft YaHei UI", size=10),
                              bg="#2C2C2E", fg=self.TEXT, insertbackground=self.TEXT,
                              relief="flat", bd=0, highlightthickness=1,
                              highlightbackground=self.EDGE, highlightcolor="#0A84FF")
                en.bind("<FocusIn>", lambda _e, w=en: setattr(self, "_last_entry", w))
                self._entries[name] = en
            return en

        def refocus_later() -> None:
            w = self._last_entry or self._entries.get("base_url")
            if w is not None:
                root.after(60, w.focus_set)

        def open_model_menu() -> None:
            self._mode[0] = 6
            self._toast = ""
            apply_geom(hh_for_mode(6))
            draw()
            root.deiconify()
            root.lift()
            set_active(True)
            root.after(50, lambda: root.focus_force())

        def open_model_page(m: int) -> None:
            loader = self.load_voice_model if m == 7 else self.load_task_model
            try:
                cfg = dict(loader()) if callable(loader) else {}
            except Exception:
                cfg = {}
            self._form = {"protocol": str(cfg.get("protocol", "")), "base_url": str(cfg.get("base_url", "")),
                          "api_key": str(cfg.get("api_key", "")), "model": str(cfg.get("model", "")),
                          "thinking": bool(cfg.get("thinking", False))}
            ids = [p[0] for p in (VOICE_PROTOCOLS if m == 7 else TASK_PROTOCOLS)]
            if self._form["protocol"] not in ids:
                self._form["protocol"] = ids[0]
            for k in ("base_url", "api_key", "model"):
                w = ensure_entry(k)
                w.delete(0, "end")
                w.insert(0, self._form[k])
            self._mode[0] = m
            self._toast = ""
            apply_geom(hh_for_mode(m))
            draw()
            root.deiconify()
            root.lift()
            set_active(True)
            root.after(80, lambda: (root.focus_force(), ensure_entry("base_url").focus_set()))

        def cycle_protocol() -> None:
            m = self._mode[0]
            plist = VOICE_PROTOCOLS if m == 7 else TASK_PROTOCOLS
            ids = [p[0] for p in plist]
            cur = self._form.get("protocol", ids[0])
            idx = ids.index(cur) if cur in ids else 0
            old = plist[idx]
            new = plist[(idx + 1) % len(plist)]
            self._form["protocol"] = new[0]
            wb = ensure_entry("base_url")
            if wb.get().strip() in (old[2], ""):
                wb.delete(0, "end")
                wb.insert(0, new[2])
            if m == 7:
                wm = ensure_entry("model")
                old_def = old[3] if len(old) > 3 else ""
                new_def = new[3] if len(new) > 3 else ""
                if wm.get().strip() in (old_def, ""):
                    wm.delete(0, "end")
                    wm.insert(0, new_def)
            else:
                wm = ensure_entry("model")
                old_def = TASK_DEFAULT_MODELS.get(old[0], "")
                new_def = TASK_DEFAULT_MODELS.get(new[0], "")
                if wm.get().strip() in (old_def, ""):
                    wm.delete(0, "end")
                    wm.insert(0, new_def)
            draw()
            refocus_later()

        def set_thinking(v: bool) -> None:
            self._form["thinking"] = bool(v)
            draw()
            refocus_later()

        def open_settings_main() -> None:
            try:
                prev_fg[0] = user32.GetForegroundWindow()
            except Exception:
                prev_fg[0] = 0
            self._mode[0] = 1
            self._toast = ""
            apply_geom(hh_for_mode(1))
            root.deiconify()
            root.lift()
            set_active(True)
            draw()
            root.after(60, lambda: root.focus_force())

        def close_settings() -> None:
            self._mode[0] = 0
            self._toast = ""
            set_active(False)
            try:
                if prev_fg[0] and prev_fg[0] != hwnd:
                    user32.SetForegroundWindow(prev_fg[0])
            except Exception:
                pass
            apply_geom(hh_for_mode(0))
            if snap is None or snap.get("state") is None:
                root.withdraw()
            else:
                draw()

        def back_to_main() -> None:
            self._mode[0] = 1
            self._toast = ""
            apply_geom(hh_for_mode(1))
            draw()

        def open_page(m: int) -> None:
            self._mode[0] = m
            self._toast = ""
            apply_geom(hh_for_mode(m))
            ed = ensure_edit()
            ed.delete("1.0", "end")
            if m == 2 and callable(self.load_terms):
                try:
                    ed.insert("1.0", "\n".join(self.load_terms()))
                except Exception:
                    pass
            draw()
            root.deiconify()
            root.lift()
            set_active(True)
            root.after(80, lambda: (root.focus_force(), ed.focus_set()))

        def list_items(kind: int) -> list[str]:
            if kind == 0:
                fn = self.load_terms if callable(self.load_terms) else load_voice_terms
            else:
                fn = self.load_rules if callable(self.load_rules) else list_memory_rules
            try:
                return [str(x) for x in fn()]
            except Exception:
                return []

        def open_list(kind: int) -> None:
            self._list_kind = kind
            self._list_scroll = 0
            self._list_sel = -1
            self._toast = ""
            self._mode[0] = 9 if kind == 0 else 10
            apply_geom(hh_for_mode(self._mode[0]))
            draw()
            root.deiconify()
            root.lift()
            set_active(True)
            root.after(50, lambda: root.focus_force())

        def back_to_editor() -> None:
            open_page(2 if self._list_kind == 0 else 3)

        def return_to_list(sel: int = -1) -> None:
            kind = self._edit_kind
            self._list_kind = kind
            self._mode[0] = 9 if kind == 0 else 10
            self._list_sel = sel
            apply_geom(hh_for_mode(self._mode[0]))
            draw()
            root.deiconify()
            root.lift()
            set_active(True)
            root.after(50, lambda: root.focus_force())

        def open_item_edit(idx: int) -> None:
            items = list_items(self._list_kind)
            if not (0 <= idx < len(items)):
                return
            self._edit_kind = self._list_kind
            self._edit_idx = idx
            self._toast = ""
            self._mode[0] = 11 if self._edit_kind == 0 else 12
            apply_geom(hh_for_mode(self._mode[0]))
            ed = ensure_edit()
            ed.delete("1.0", "end")
            ed.insert("1.0", items[idx])
            draw()
            root.deiconify()
            root.lift()
            set_active(True)
            root.after(80, lambda: (root.focus_force(), ed.focus_set()))

        def delete_selected() -> None:
            idx = self._list_sel
            kind = self._list_kind
            if idx < 0:
                return
            try:
                if kind == 0:
                    fn = self.delete_term if callable(self.delete_term) else delete_voice_term
                else:
                    fn = self.delete_rule if callable(self.delete_rule) else delete_memory_rule
                fn(idx)
                self._toast = f"已删除第 {idx + 1} 条"
            except Exception as exc:
                self._toast = ("删除失败: " + str(exc))[:40]
            self._list_sel = -1
            items = list_items(kind)
            self._list_scroll = max(0, min(self._list_scroll, max(0, len(items) - LIST_VISIBLE)))
            draw()

        def collect_form() -> dict:
            cfg = dict(self._form)
            for k in ("base_url", "api_key", "model"):
                cfg[k] = ensure_entry(k).get().strip()
            cfg["thinking"] = bool(self._form.get("thinking", False))
            return cfg

        def do_save() -> None:
            m = self._mode[0]
            if m in (7, 8):
                cfg = collect_form()
                if not cfg.get("base_url"):
                    self._toast = "接口地址不能为空"
                    draw()
                    refocus_later()
                    return
                proto, base_url = cfg.get("protocol", ""), cfg.get("base_url", "")
                if m == 7:
                    if proto == "volc-realtime" and not base_url.lower().startswith(("ws://", "wss://")):
                        self._toast = "火山协议接口地址需以 wss:// 开头"
                        draw()
                        refocus_later()
                        return
                    if proto in ("deepseek-asr", "openai-asr") and not base_url.lower().startswith(("http://", "https://")):
                        self._toast = "接口地址需以 http:// 或 https:// 开头"
                        draw()
                        refocus_later()
                        return
                elif not base_url.lower().startswith(("http://", "https://")):
                    self._toast = "接口地址需以 http:// 或 https:// 开头"
                    draw()
                    refocus_later()
                    return
                if m == 8 and not cfg.get("model"):
                    self._toast = "模型名称不能为空"
                    draw()
                    refocus_later()
                    return
                if m == 7 and cfg.get("protocol") != "deepseek-asr" and not cfg.get("model"):
                    self._toast = "模型名称不能为空"
                    draw()
                    refocus_later()
                    return
                saver = self.save_voice_model if m == 7 else self.save_task_model
                try:
                    saved = saver(cfg) if callable(saver) else cfg
                    self._form = dict(saved)
                    self._toast = "已保存（下次说话/任务生效）"
                except Exception as exc:
                    self._toast = ("保存失败: " + str(exc))[:40]
                draw()
                refocus_later()
                return
            if m in (11, 12):
                ed = ensure_edit()
                new = " ".join(ed.get("1.0", "end-1c").split()).strip()
                if not new:
                    self._toast = "内容不能为空，未保存"
                    draw()
                    root.after(60, lambda: ed.focus_set())
                    return
                try:
                    if self._edit_kind == 0:
                        fn = self.edit_term if callable(self.edit_term) else update_voice_term
                    else:
                        fn = self.edit_rule if callable(self.edit_rule) else update_memory_rule
                    fn(self._edit_idx, new)
                    self._toast = "已保存修改"
                except Exception as exc:
                    self._toast = ("保存失败: " + str(exc))[:40]
                    draw()
                    return
                return_to_list(-1)
                return
            ed = ensure_edit()
            txt = ed.get("1.0", "end-1c")
            if m == 2:
                terms = self.save_terms(txt) if callable(self.save_terms) else parse_voice_terms(txt)
                ed.delete("1.0", "end")
                ed.insert("1.0", "\n".join(terms))
                self._toast = f"已保存 {len(terms)} 条语音特化"
            else:
                try:
                    n = self.save_rules(txt) if callable(self.save_rules) else 0
                except ValueError as exc:
                    self._toast = str(exc)[:48]
                    draw()
                    root.after(60, lambda: ed.focus_set())
                    return
                if n:
                    ed.delete("1.0", "end")
                    self._toast = f"已保存 {n} 条到底层记忆"
                else:
                    self._toast = "没输入内容，未保存"
            draw()
            root.after(60, lambda: ed.focus_set())

        def _hit(box, px, py):
            return box[0] <= px <= box[2] and box[1] <= py <= box[3]

        def _click(event):
            px, py = event.x, event.y
            m = self._mode[0]
            if m == 1:
                if _hit(OPT1_BOX, px, py):
                    open_page(2)
                elif _hit(OPT2_BOX, px, py):
                    open_page(3)
                elif _hit(OPT3_BOX, px, py):
                    open_model_menu()
                elif _hit(SET_CLOSE_BOX, px, py):
                    close_settings()
                return
            if m == 6:
                if _hit(MOPT1_BOX, px, py):
                    open_model_page(7)
                elif _hit(MOPT2_BOX, px, py):
                    open_model_page(8)
                elif _hit(M_BACK_BOX, px, py):
                    back_to_main()
                return
            if m in (7, 8):
                bb, sb = page_boxes(hh_for_mode(m))
                if _hit(bb, px, py):
                    open_model_menu()
                elif _hit(sb, px, py):
                    do_save()
                elif _hit(PROTO_BOX, px, py):
                    cycle_protocol()
                elif _hit(THK_OFF_BOX, px, py):
                    set_thinking(False)
                elif _hit(THK_ON_BOX, px, py):
                    set_thinking(True)
                return
            if m in (2, 3):
                bb, ab, sb = editor_boxes(hh_for_mode(m))
                if _hit(bb, px, py):
                    back_to_main()
                elif _hit(ab, px, py):
                    open_list(0 if m == 2 else 1)
                elif _hit(sb, px, py):
                    do_save()
                return
            if m in (9, 10):
                hh_now = hh_for_mode(m)
                items = list_items(self._list_kind)
                n = len(items)
                bb, cb = page_boxes(hh_now)
                if _hit(bb, px, py):
                    back_to_editor()
                    return
                if _hit(cb, px, py):
                    close_settings()
                    return
                if 0 <= self._list_sel < n:
                    if _hit(LIST_EDIT_BOX, px, py):
                        open_item_edit(self._list_sel)
                        return
                    if _hit(LIST_DEL_BOX, px, py):
                        delete_selected()
                        return
                for slot in range(LIST_VISIBLE):
                    idx = self._list_scroll + slot
                    if idx >= n:
                        break
                    top = LIST_FIRST_TOP + slot * LIST_ROW_H
                    if _hit((18, top, 422, top + 54), px, py):
                        self._list_sel = -1 if self._list_sel == idx else idx
                        self._toast = ""
                        draw()
                        return
                return
            if m in (11, 12):
                bb, sb = page_boxes(hh_for_mode(m))
                if _hit(bb, px, py):
                    self._toast = ""
                    return_to_list(-1)
                elif _hit(sb, px, py):
                    do_save()
                return
            cur = snap
            if cur is None or cur.get("state") is None:
                return
            if _hit(self.CHEV_BOX, px, py):
                self._expanded[0] = not self._expanded[0]
                apply_geom(hh_for_mode(0))
                draw()
                return
            gear, tb, cb = nbtn_boxes(hh_for_mode(0))
            if _hit(gear, px, py):
                open_settings_main()
                return
            if _hit(cb, px, py):
                act = "cancel"
            elif cur.get("toggle") in ("stop", "resume") and _hit(tb, px, py):
                act = "toggle"
            else:
                return
            if self.on_action is not None:
                try:
                    self.on_action(act)
                except Exception:
                    pass

        def _motion(event):
            px, py = event.x, event.y
            m = self._mode[0]
            if m == 1:
                over = (_hit(OPT1_BOX, px, py) or _hit(OPT2_BOX, px, py)
                        or _hit(OPT3_BOX, px, py) or _hit(SET_CLOSE_BOX, px, py))
            elif m == 6:
                over = _hit(MOPT1_BOX, px, py) or _hit(MOPT2_BOX, px, py) or _hit(M_BACK_BOX, px, py)
            elif m in (7, 8):
                bb, sb = page_boxes(hh_for_mode(m))
                over = (_hit(bb, px, py) or _hit(sb, px, py) or _hit(PROTO_BOX, px, py)
                        or _hit(THK_OFF_BOX, px, py) or _hit(THK_ON_BOX, px, py))
            elif m in (2, 3):
                bb, ab, sb = editor_boxes(hh_for_mode(m))
                over = _hit(bb, px, py) or _hit(ab, px, py) or _hit(sb, px, py)
            elif m in (9, 10):
                hh_now = hh_for_mode(m)
                items = list_items(self._list_kind)
                n = len(items)
                bb, cb = page_boxes(hh_now)
                over = _hit(bb, px, py) or _hit(cb, px, py)
                if 0 <= self._list_sel < n:
                    over = over or _hit(LIST_EDIT_BOX, px, py) or _hit(LIST_DEL_BOX, px, py)
                for slot in range(LIST_VISIBLE):
                    idx = self._list_scroll + slot
                    if idx >= n:
                        break
                    top = LIST_FIRST_TOP + slot * LIST_ROW_H
                    if _hit((18, top, 422, top + 54), px, py):
                        over = True
                        break
            elif m in (11, 12):
                bb, sb = page_boxes(hh_for_mode(m))
                over = _hit(bb, px, py) or _hit(sb, px, py)
            else:
                cur = snap
                gear, tb, cb = nbtn_boxes(hh_for_mode(0))
                over = (_hit(self.CHEV_BOX, px, py) or _hit(gear, px, py) or _hit(cb, px, py)
                        or (cur is not None and cur.get("toggle") in ("stop", "resume")
                            and _hit(tb, px, py)))
            cv.configure(cursor="hand2" if over else "")

        def _wheel(event):
            if self._mode[0] in (9, 10):
                items = list_items(self._list_kind)
                max_scroll = max(0, len(items) - LIST_VISIBLE)
                if max_scroll:
                    step = -1 if getattr(event, "delta", 0) > 0 else 1
                    new = max(0, min(max_scroll, self._list_scroll + step))
                    if new != self._list_scroll:
                        self._list_scroll = new
                        if self._list_sel >= 0 and not (new <= self._list_sel < new + LIST_VISIBLE):
                            self._list_sel = -1
                        draw()
                return "break"

        cv.bind("<Button-1>", _click)
        cv.bind("<Motion>", _motion)
        cv.bind("<MouseWheel>", _wheel)
        root.bind("<MouseWheel>", _wheel)
        cv.bind("<Button-4>", lambda _e: _wheel(type("W", (), {"delta": 120})()))
        cv.bind("<Button-5>", lambda _e: _wheel(type("W", (), {"delta": -120})()))
        def on_escape(_e) -> None:
            m = self._mode[0]
            if m in (7, 8):
                open_model_menu()
            elif m in (11, 12):
                self._toast = ""
                return_to_list(-1)
            elif m in (9, 10):
                back_to_editor()
            elif m == 6:
                back_to_main()
            elif m in (2, 3):
                back_to_main()
            elif m == 1:
                close_settings()

        root.bind("<Escape>", on_escape)
        WDA_EXCLUDEFROMCAPTURE = 0x00000011
        try:
            hwnd = user32.GetParent(cv.winfo_id()) or cv.winfo_id()
            ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            # Keep the HUD visible on the monitor but transparent to screen
            # capture (mss/BitBlt), so the planner sees the app underneath.
            # SetWindowDisplayAffinity only works on the true top-level
            # window: root.winfo_id() is a TkChild, its parent is TkTopLevel.
            try:
                top = user32.GetParent(root.winfo_id()) or root.winfo_id()
                user32.SetWindowDisplayAffinity(top, WDA_EXCLUDEFROMCAPTURE)
            except Exception:
                pass
        except Exception:
            hwnd = None
        self._ready.set()

        f_title = tkfont.Font(family="Microsoft YaHei UI", size=11, weight="bold")
        f_time = tkfont.Font(family="Microsoft YaHei UI", size=10)
        f_label = tkfont.Font(family="Microsoft YaHei UI", size=9, weight="bold")
        f_body = tkfont.Font(family="Microsoft YaHei UI", size=9)
        body_w = self.W - 44 - 18

        def ellipsize(text: str, fnt, maxw: int) -> str:
            text = " ".join(str(text).split())
            if not text:
                return ""
            if fnt.measure(text) <= maxw:
                return text
            lo, hi = 0, len(text)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if fnt.measure(text[:mid] + "…") <= maxw:
                    lo = mid
                else:
                    hi = mid - 1
            return text[:lo] + "…"

        def wrap_lines(text: str, fnt, maxw: int, max_lines: int = 5) -> list[str]:
            text = " ".join(str(text).split())
            if not text:
                return []
            lines: list[str] = []
            cur = ""
            for ch in text:
                if cur and fnt.measure(cur + ch) > maxw:
                    lines.append(cur)
                    cur = ch
                else:
                    cur += ch
            if cur:
                lines.append(cur)
            if len(lines) > max_lines:
                lines = lines[:max_lines]
                last = lines[-1]
                while last and fnt.measure(last + "…") > maxw:
                    last = last[:-1]
                lines[-1] = last + "…"
            return lines

        def fmt_time(sec: float) -> str:
            s = max(0, int(sec))
            return f"{s // 60}:{s % 60:02d}"

        snap: "dict | None" = None

        def button(box, label, fg):
            cv.create_polygon(_round_rect_box_pts(box, 13.0), smooth=False, fill="#3A3A3C", outline="")
            cv.create_text((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, text=label, anchor="center",
                           fill=fg, font=f_label)

        def draw() -> None:
            if self._mode[0] != 0:
                draw_settings()
                return
            if snap is None or snap.get("state") is None:
                return
            st = snap.get("state", "running")
            color, label = self.STATES.get(st, self.STATES["running"])
            hh_now = self.EXPANDED_H if self._expanded[0] else self.H
            cv.delete("all")
            for inset, fill in ((0.0, self.EDGE), (1.3, self.PILL)):
                cv.create_polygon(_round_rect_pts(self.W, hh_now, inset, 22.0), smooth=False,
                                  fill=fill, outline="")
            now = time.monotonic()
            t0 = snap.get("t0") or now
            elapsed = snap.get("final")
            if elapsed is None:
                elapsed = max(0.0, now - t0)
            if st == "listening":
                r = 5.0 + 2.0 * (0.5 + 0.5 * math.sin((now - t0) * 6.0))
            elif st == "transcribing":
                r = 4.5 + 1.4 * (0.5 + 0.5 * math.sin(now * 9.0))
            elif st == "thinking":
                r = 4.5 + 1.2 * (0.5 + 0.5 * math.sin(now * 5.0))
            elif st == "running":
                r = 4.5 + 1.0 * (0.5 + 0.5 * math.sin(now * 3.0))
            else:
                r = 4.5
            cx, cy = 28.0, 27.0
            cv.create_oval(cx - r, cy - r, cx + r, cy + r, fill=color, outline="")
            cv.create_text(44, 26, text=label, anchor="w", fill=self.TEXT, font=f_title)
            prog = snap.get("progress") or ""
            if prog:
                px = 44 + f_title.measure(label) + 10
                avail = (self.W - 84) - px
                if avail > 50:
                    cv.create_text(px, 27, text="· " + ellipsize(prog, f_body, avail),
                                   anchor="w", fill=self.TRACK, font=f_body)
            cv.create_text(self.W - 56, 27, text=fmt_time(elapsed), anchor="e", fill=self.TRACK, font=f_time)
            cv.create_text(self.W - 24, 25, text="▴" if self._expanded[0] else "▾", anchor="center",
                           fill=self.TEXT if self._expanded[0] else self.TRACK, font=f_title)
            cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)

            heard = snap.get("heard") or ""
            reply = snap.get("reply") or ""
            gear, tb, cb = nbtn_boxes(hh_now)
            toggle = snap.get("toggle")

            if not self._expanded[0]:
                cv.create_text(20, 70, text="你", anchor="w", fill=self.DIM, font=f_label)
                cv.create_text(44, 70, text=ellipsize(heard, f_body, body_w) or "…", anchor="w",
                               fill=self.TEXT if heard else self.SEP, font=f_body)
                cv.create_text(20, 96, text="AI", anchor="w", fill=self.DIM, font=f_label)
                cv.create_text(44, 96, text=ellipsize(reply, f_body, body_w) or "…", anchor="w",
                               fill=self.TEXT if reply else self.SEP, font=f_body)
                action = snap.get("action") or ""
                cv.create_text(20, 122, text="▸", anchor="w", fill=self.TRACK if action else self.SEP, font=f_body)
                if action:
                    step = snap.get("step") or 0
                    line = action + (f"  ·  第 {step} 步" if step else "")
                    cv.create_text(44, 121, text=ellipsize(line, f_body, body_w), anchor="w",
                                   fill=self.TRACK, font=f_body)
                else:
                    cv.create_text(44, 121, text="—", anchor="w", fill=self.SEP, font=f_body)
                cv.create_line(18, 134, self.W - 18, 134, fill=self.SEP)
                button(gear, "⚙ 设置", self.TRACK)
                if toggle in ("stop", "resume"):
                    button(tb, "停止" if toggle == "stop" else "继续", self.TEXT)
                button(cb, "取消", "#FF9F0A")
                return

            # ---- expanded floating panel ----
            cv.create_text(20, 64, text="当前这句", anchor="w", fill=self.DIM, font=f_label)
            lines = wrap_lines(heard, f_body, self.W - 40, 5) or ["…"]
            yy2 = 84
            for ln in lines:
                cv.create_text(20, yy2, text=ln, anchor="w", fill=self.TEXT if heard else self.SEP, font=f_body)
                yy2 += 18
            yy2 += 4
            cv.create_line(18, yy2, self.W - 18, yy2, fill=self.SEP)
            yy2 += 20
            cv.create_text(20, yy2, text="最近语音（最新在上）", anchor="w", fill=self.DIM, font=f_label)
            yy2 += 22
            hist = snap.get("history") or []
            if not hist:
                cv.create_text(20, yy2, text="（还没有）", anchor="w", fill=self.SEP, font=f_body)
                yy2 += 24
            else:
                for item in hist[:10]:
                    try:
                        t_str, txt = item[0], str(item[1])
                    except Exception:
                        t_str, txt = "", str(item)
                    line = f"{t_str}  {txt}" if t_str else txt
                    cv.create_text(20, yy2, text=ellipsize(line, f_body, self.W - 40), anchor="w",
                                   fill=self.TEXT, font=f_body)
                    yy2 += 24
            cv.create_line(18, hh_now - 48, self.W - 18, hh_now - 48, fill=self.SEP)
            button(gear, "⚙ 设置", self.TRACK)
            if toggle in ("stop", "resume"):
                button(tb, "停止" if toggle == "stop" else "继续", self.TEXT)
            button(cb, "取消", "#FF9F0A")

        def draw_list() -> None:
            m = self._mode[0]
            hh_now = hh_for_mode(m)
            cv.delete("all")
            for inset, fill in ((0.0, self.EDGE), (1.3, self.PILL)):
                cv.create_polygon(_round_rect_pts(self.W, hh_now, inset, 22.0), smooth=False,
                                  fill=fill, outline="")
            items = list_items(self._list_kind)
            n = len(items)
            max_scroll = max(0, n - LIST_VISIBLE)
            self._list_scroll = max(0, min(self._list_scroll, max_scroll))
            title = "语音特化 · 已添加" if self._list_kind == 0 else "操作记忆 · 已添加"
            cv.create_text(20, 26, text=title, anchor="w", fill=self.TEXT, font=f_title)
            cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)
            if n == 0:
                cv.create_text(20, 68, text="还没有已添加的内容", anchor="w", fill=self.DIM, font=f_body)
            else:
                end = min(n, self._list_scroll + LIST_VISIBLE)
                extra = " · 滚轮翻页" if n > LIST_VISIBLE else ""
                hint = f"共 {n} 条 · 显示 {self._list_scroll + 1}-{end}{extra} · 点一项可编辑/删除"
                cv.create_text(20, 68, text=ellipsize(hint, f_body, self.W - 40), anchor="w",
                               fill=self.DIM, font=f_body)
            for slot in range(LIST_VISIBLE):
                idx = self._list_scroll + slot
                if idx >= n:
                    break
                top = LIST_FIRST_TOP + slot * LIST_ROW_H
                box = (18, top, 422, top + 54)
                sel = idx == self._list_sel
                cv.create_polygon(_round_rect_box_pts(box, 14.0), smooth=False,
                                  fill="#3A3A3C" if sel else "#2C2C2E",
                                  outline="#0A84FF" if sel else self.EDGE)
                cv.create_text(box[0] + 18, box[1] + 19,
                               text=ellipsize(items[idx], f_title, box[2] - box[0] - 62),
                               anchor="w", fill=self.TEXT, font=f_title)
                sub = ("语音特化词条" if self._list_kind == 0 else "底层记忆规则") + f" · 第 {idx + 1} 条"
                cv.create_text(box[0] + 18, box[1] + 39, text=sub, anchor="w",
                               fill=self.DIM, font=f_body)
                cv.create_text(box[2] - 18, (box[1] + box[3]) / 2,
                               text="✓" if sel else "›", anchor="center", fill=self.TRACK, font=f_title)
            if n > LIST_VISIBLE and max_scroll:
                cv.create_line(429, LIST_FIRST_TOP, 429, LIST_FIRST_TOP + 294, fill=self.SEP, width=3)
                span = 294
                thumb = max(24, int(span * LIST_VISIBLE / n))
                pos = LIST_FIRST_TOP + int((span - thumb) * (self._list_scroll / max_scroll))
                cv.create_line(429, pos, 429, pos + thumb, fill=self.TRACK, width=3)
            if 0 <= self._list_sel < n:
                sel_text = f"已选第 {self._list_sel + 1} 条：{items[self._list_sel]}"
                cv.create_text(20, 394, text=ellipsize(sel_text, f_body, self.W - 40), anchor="w",
                               fill=self.TEXT, font=f_body)
                button(LIST_EDIT_BOX, "编辑", self.TEXT)
                button(LIST_DEL_BOX, "删除", "#FF9F0A")
            elif n > LIST_VISIBLE and self._list_scroll < max_scroll:
                cv.create_text(20, 394, text="▼ 下面还有，滚轮往下翻", anchor="w",
                               fill=self.DIM, font=f_body)
            if self._toast:
                cv.create_text(20, 462, text=ellipsize(self._toast, f_body, 286), anchor="w",
                               fill="#30D158", font=f_body)
            bb, cb = page_boxes(hh_now)
            button(bb, "返回", self.TEXT)
            button(cb, "关闭", self.TEXT)

        def draw_item_edit() -> None:
            m = self._mode[0]
            hh_now = hh_for_mode(m)
            cv.delete("all")
            for inset, fill in ((0.0, self.EDGE), (1.3, self.PILL)):
                cv.create_polygon(_round_rect_pts(self.W, hh_now, inset, 22.0), smooth=False,
                                  fill=fill, outline="")
            title = "编辑语音特化" if self._edit_kind == 0 else "编辑操作记忆"
            cv.create_text(20, 26, text=title, anchor="w", fill=self.TEXT, font=f_title)
            cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)
            cv.create_text(20, 66, text="改完点保存；点返回不保存。", anchor="w", fill=self.DIM, font=f_body)
            ed = ensure_edit()
            top = 86
            edit_h = max(40, (hh_now - 66) - top)
            cv.create_window(20, top, anchor="nw", width=self.W - 40, height=edit_h, window=ed)
            if self._toast:
                cv.create_text(20, hh_now - 54, text=ellipsize(self._toast, f_body, 286), anchor="w",
                               fill="#30D158", font=f_body)
            bb, sb = page_boxes(hh_now)
            button(bb, "返回", self.TEXT)
            button(sb, "保存", "#30D158")

        def draw_settings() -> None:
            m = self._mode[0]
            if m in (9, 10):
                draw_list()
                return
            if m in (11, 12):
                draw_item_edit()
                return
            hh_now = hh_for_mode(m)
            cv.delete("all")
            for inset, fill in ((0.0, self.EDGE), (1.3, self.PILL)):
                cv.create_polygon(_round_rect_pts(self.W, hh_now, inset, 22.0), smooth=False,
                                  fill=fill, outline="")
            if m == 1:
                cv.create_text(20, 26, text="设置", anchor="w", fill=self.TEXT, font=f_title)
                cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)
                for box, title, sub in ((OPT1_BOX, "语音特化", "常用名字 / 词组，识别时优先考虑"),
                                        (OPT2_BOX, "操作记忆", "长期指令，保存追加到底层记忆"),
                                        (OPT3_BOX, "模型配置", "语音识别模型 + 操作规划模型")):
                    cv.create_polygon(_round_rect_box_pts(box, 14.0), smooth=False,
                                      fill="#2C2C2E", outline=self.EDGE)
                    cv.create_text(box[0] + 18, box[1] + 19, text=title, anchor="w", fill=self.TEXT, font=f_title)
                    cv.create_text(box[0] + 18, box[1] + 39, text=sub, anchor="w", fill=self.DIM, font=f_body)
                    cv.create_text(box[2] - 20, (box[1] + box[3]) / 2, text="›", anchor="center",
                                   fill=self.TRACK, font=f_title)
                try:
                    nt = len(self.load_terms()) if callable(self.load_terms) else 0
                    nr = self.rule_count() if callable(self.rule_count) else 0
                except Exception:
                    nt = nr = 0
                cv.create_text(20, 274, text=f"语音特化 {nt} 条 · 操作记忆 {nr} 条规则", anchor="w",
                               fill=self.TRACK, font=f_body)
                button(SET_CLOSE_BOX, "关闭", self.TEXT)
                return
            if m == 6:
                cv.create_text(20, 26, text="模型配置", anchor="w", fill=self.TEXT, font=f_title)
                cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)
                for box, title, sub in ((MOPT1_BOX, "语音模型配置", "语音识别 ASR：接口 / 协议 / Key / 模型"),
                                        (MOPT2_BOX, "操作模型配置", "操作电脑的规划模型：接口 / 协议 / Key / 模型 / 思考")):
                    cv.create_polygon(_round_rect_box_pts(box, 14.0), smooth=False,
                                      fill="#2C2C2E", outline=self.EDGE)
                    cv.create_text(box[0] + 18, box[1] + 19, text=title, anchor="w", fill=self.TEXT, font=f_title)
                    cv.create_text(box[0] + 18, box[1] + 39, text=sub, anchor="w", fill=self.DIM, font=f_body)
                    cv.create_text(box[2] - 20, (box[1] + box[3]) / 2, text="›", anchor="center",
                                   fill=self.TRACK, font=f_title)
                try:
                    vc = self.load_voice_model() if callable(self.load_voice_model) else {}
                    tc = self.load_task_model() if callable(self.load_task_model) else {}
                    summary = f"当前：语音 {vc.get('protocol', '?')} · 操作 {tc.get('protocol', '?')}:{tc.get('model', '')}"
                except Exception:
                    summary = ""
                if summary:
                    cv.create_text(120, 207, text=ellipsize(summary, f_body, 300), anchor="w",
                                   fill=self.DIM, font=f_body)
                button(M_BACK_BOX, "返回", self.TEXT)
                return
            if m in (7, 8):
                is_voice = (m == 7)
                title = "语音模型配置" if is_voice else "操作模型配置"
                cv.create_text(20, 26, text=title, anchor="w", fill=self.TEXT, font=f_title)
                cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)
                for lab, ly, key in (("接口地址", 66, "base_url"), ("API Key", 182, "api_key"),
                                     ("模型名称", 238, "model")):
                    cv.create_text(20, ly, text=lab, anchor="w", fill=self.DIM, font=f_label)
                    w = ensure_entry(key)
                    cv.create_window(20, ENTRY_YS[key], anchor="nw", width=self.W - 40, height=30, window=w)
                cv.create_text(20, 124, text="协议", anchor="w", fill=self.DIM, font=f_label)
                plist = VOICE_PROTOCOLS if is_voice else TASK_PROTOCOLS
                cur = self._form.get("protocol") or plist[0][0]
                lab = next((p[1] for p in plist if p[0] == cur), cur)
                cv.create_polygon(_round_rect_box_pts(PROTO_BOX, 13.0), smooth=False,
                                  fill="#2C2C2E", outline=self.EDGE)
                cv.create_text(34, (PROTO_BOX[1] + PROTO_BOX[3]) / 2, text=f"{lab}  ({cur})  ▾",
                               anchor="w", fill=self.TEXT, font=f_body)
                cv.create_text(20, 296, text="思考", anchor="w", fill=self.DIM, font=f_label)
                on_thk = bool(self._form.get("thinking", False))
                for box, word, sel in ((THK_OFF_BOX, "关", not on_thk), (THK_ON_BOX, "开", on_thk)):
                    cv.create_polygon(_round_rect_box_pts(box, 12.0), smooth=False,
                                      fill="#0A84FF" if sel else "#3A3A3C", outline="")
                    cv.create_text((box[0] + box[2]) / 2, (box[1] + box[3]) / 2, text=word, anchor="center",
                                   fill="#FFFFFF" if sel else self.TRACK, font=f_label)
                cv.create_text(238, 320, text="（语音识别通常无此参数）" if is_voice else "（部分协议按模型默认）",
                               anchor="w", fill=self.DIM, font=f_body)
                hint = ("火山协议支持边说边识别；其他协议松手后整句识别。接口地址填完整地址。"
                        if is_voice else
                        "接口地址填 API 基址（不含 /chat/completions）；思考「关」对 OpenAI 兼容 / Ollama 等发 "
                        "reasoning_effort=none，其他协议按模型默认。")
                hy = 352
                for ln in wrap_lines(hint, f_body, self.W - 40, 2):
                    cv.create_text(20, hy, text=ln, anchor="w", fill=self.DIM, font=f_body)
                    hy += 18
                if self._toast:
                    cv.create_text(20, hh_now - 52, text=ellipsize(self._toast, f_body, 286), anchor="w",
                                   fill="#30D158", font=f_body)
                bb, sb = page_boxes(hh_now)
                button(bb, "返回", self.TEXT)
                button(sb, "保存", "#30D158")
                return
            title = "语音特化" if m == 2 else "操作记忆"
            hint = ("输入常用名称、词组或句子，用标点或换行隔开；保存后识别时优先考虑。"
                    if m == 2 else "输入要它长期遵守的指令（每条一行）；保存后追加到底层记忆，不覆盖已有规则。")
            cv.create_text(20, 26, text=title, anchor="w", fill=self.TEXT, font=f_title)
            cv.create_line(18, 48, self.W - 18, 48, fill=self.SEP)
            hy = 62
            for ln in wrap_lines(hint, f_body, self.W - 40, 2):
                cv.create_text(20, hy, text=ln, anchor="w", fill=self.DIM, font=f_body)
                hy += 18
            top = max(96, hy + 8)
            edit_h = max(40, (hh_now - 66) - top)
            ed = ensure_edit()
            cv.create_window(20, top, anchor="nw", width=self.W - 40, height=edit_h, window=ed)
            if self._toast:
                cv.create_text(20, hh_now - 52, text=ellipsize(self._toast, f_body, 286), anchor="w",
                               fill="#30D158", font=f_body)
            bb, ab, sb = editor_boxes(hh_now)
            button(bb, "返回", self.TEXT)
            button(ab, "已添加", self.TEXT)
            button(sb, "保存", "#30D158")

        last_state = [None]
        last_layout = [None, 0.0]

        def tick() -> None:
            nonlocal snap
            changed = False
            try:
                while True:
                    snap = self._q.get_nowait()
                    changed = True
            except queue.Empty:
                pass
            # Re-dock the HUD when the display layout changes at runtime
            # (external monitor unplugged/plugged, resolution or scaling).
            now_t = time.monotonic()
            if now_t - last_layout[1] >= 0.5:
                last_layout[1] = now_t
                lk = (root.winfo_screenwidth(), root.winfo_screenheight(), screen_layout()[1])
                if last_layout[0] is None:
                    last_layout[0] = lk
                elif lk != last_layout[0]:
                    last_layout[0] = lk
                    apply_geom(hh_for_mode(self._mode[0]))
                    changed = True
                    if self._mode[0] != 0:
                        draw()
            if self._mode[0] != 0:
                root.after(50, tick)
                return
            if snap is None or snap.get("state") is None:
                if changed:
                    root.withdraw()
            else:
                st = snap.get("state")
                # A new utterance starts listening: fold the history panel back
                # to the collapsed pill so it never blocks clicks to the app
                # underneath (e.g. WeChat's input box / maximised window).
                if (st == "listening" and last_state[0] != "listening"
                        and self._expanded[0]):
                    self._expanded[0] = False
                    apply_geom(hh_for_mode(0))
                last_state[0] = st
                if changed:
                    root.deiconify()
                    root.lift()
                draw()
            root.after(50, tick)

        tick()
        root.mainloop()


# --------------------------------------------------------------------------- audio (winmm waveIn)

winmm = ctypes.WinDLL("winmm")


class WAVEFORMATEX(ctypes.Structure):
    _pack_ = 1
    _fields_ = [
        ("wFormatTag", wt.WORD), ("nChannels", wt.WORD), ("nSamplesPerSec", wt.DWORD),
        ("nAvgBytesPerSec", wt.DWORD), ("nBlockAlign", wt.WORD),
        ("wBitsPerSample", wt.WORD), ("cbSize", wt.WORD),
    ]


class WAVEHDR(ctypes.Structure):
    _fields_ = [
        ("lpData", ctypes.c_void_p), ("dwBufferLength", wt.DWORD), ("dwBytesRecorded", wt.DWORD),
        ("dwUser", ctypes.c_size_t), ("dwFlags", wt.DWORD), ("dwLoops", wt.DWORD),
        ("lpNext", ctypes.c_void_p), ("reserved", ctypes.c_size_t),
    ]


winmm.waveInOpen.argtypes = [ctypes.POINTER(ctypes.c_void_p), wt.UINT, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_size_t, wt.DWORD]
winmm.waveInPrepareHeader.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
winmm.waveInAddBuffer.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.UINT]
winmm.waveInStart.argtypes = [ctypes.c_void_p]
winmm.waveInStop.argtypes = [ctypes.c_void_p]
winmm.waveInReset.argtypes = [ctypes.c_void_p]
winmm.waveInClose.argtypes = [ctypes.c_void_p]
winmm.waveInUnprepareHeader.argtypes = [ctypes.c_void_p, ctypes.c_void_p, wt.UINT]

WHDR_DONE = 0x1
NB_BUFFERS = 16
BUFFER_BYTES = 3200  # 100 ms of 16 kHz mono s16


class Recorder:
    """WinMM waveIn -> raw 16 kHz mono s16 PCM in memory.

    The device is opened once (waveInOpen costs ~0.7 s on this machine) and
    stays open while idle without capturing; each push-to-talk cycle is just
    prepare/add buffers + waveInStart (first audio in ~0.1 s)."""

    def __init__(self) -> None:
        self.handle = ctypes.c_void_p()
        self.opened = False
        self.buffers: list = []
        self.hdrs: list[WAVEHDR] = []
        self.buf = bytearray()
        self.first = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def open(self) -> bool:
        if self.opened:
            return True
        fmt = WAVEFORMATEX(1, 1, RATE, RATE * 2, 2, 16, 0)
        if winmm.waveInOpen(ctypes.byref(self.handle), 0xFFFFFFFF, ctypes.byref(fmt), 0, 0, 0) != 0:
            self.handle = ctypes.c_void_p()
            return False
        self.opened = True
        return True

    def start(self) -> bool:
        if not self.open():
            return False
        self.buf = bytearray()
        self.first = threading.Event()
        self._stop = threading.Event()
        self.buffers = []
        self.hdrs = []
        for _ in range(NB_BUFFERS):
            buf = ctypes.create_string_buffer(BUFFER_BYTES)
            hdr = WAVEHDR()
            hdr.lpData = ctypes.addressof(buf)
            hdr.dwBufferLength = BUFFER_BYTES
            if winmm.waveInPrepareHeader(self.handle, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                break
            if winmm.waveInAddBuffer(self.handle, ctypes.byref(hdr), ctypes.sizeof(hdr)) != 0:
                break
            self.buffers.append(buf)
            self.hdrs.append(hdr)
        if not self.hdrs or winmm.waveInStart(self.handle) != 0:
            self.stop()
            return False
        self._thread = threading.Thread(target=self._pump, daemon=True)
        self._thread.start()
        return True

    def _pump(self) -> None:
        while not self._stop.is_set():
            for i, hdr in enumerate(self.hdrs):
                if hdr.dwFlags & WHDR_DONE:
                    self.buf.extend(self.buffers[i].raw[: hdr.dwBytesRecorded])
                    self.first.set()
                    winmm.waveInUnprepareHeader(self.handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    winmm.waveInPrepareHeader(self.handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                    winmm.waveInAddBuffer(self.handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            time.sleep(0.01)

    def stop(self) -> bytes:
        if not self.opened or not self.hdrs:
            return bytes(self.buf)
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        winmm.waveInStop(self.handle)
        winmm.waveInReset(self.handle)
        for i, hdr in enumerate(self.hdrs):
            if hdr.dwFlags & WHDR_DONE:
                self.buf.extend(self.buffers[i].raw[: hdr.dwBytesRecorded])
        for hdr in self.hdrs:
            winmm.waveInUnprepareHeader(self.handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
        self.hdrs = []
        self.buffers = []
        return bytes(self.buf)

    def close(self) -> None:
        if self.opened:
            try:
                winmm.waveInClose(self.handle)
            except Exception:
                pass
            self.handle = ctypes.c_void_p()
            self.opened = False


def pcm_to_wav(pcm: bytes) -> bytes:
    bio = io.BytesIO()
    with wave.open(bio, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return bio.getvalue()


def _multipart_asr(url: str, wav_bytes: bytes, api_key: str = "", fields: dict | None = None) -> str:
    boundary = "----freefallvoice" + uuid.uuid4().hex
    body = bytearray()
    for k, v in (fields or {}).items():
        if v in (None, ""):
            continue
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n"
                 f"{v}\r\n").encode("utf-8")
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"audio.wav\"\r\n"
             "Content-Type: audio/wav\r\n\r\n").encode("ascii")
    body += wav_bytes
    body += f"\r\n--{boundary}--\r\n".encode("ascii")
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    if api_key:
        headers["authorization"] = "Bearer " + api_key
    req = urllib.request.Request(url, data=bytes(body), method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8", "replace")
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return str(data.get("text") or data.get("transcript") or "").strip()
    except ValueError:
        pass
    return raw.strip()


def deepseek_transcribe(wav_bytes: bytes, url: str | None = None, key: str | None = None,
                        model: str | None = None) -> str:
    key = key if key is not None else deepseek_key()
    if not key:
        raise RuntimeError("no DeepSeek key in " + str(KEY_CONFIG))
    fields = {"model": model} if model else None
    return _multipart_asr(url or ASR_URL, wav_bytes, key, fields)


def openai_transcribe(wav_bytes: bytes, url: str | None = None, key: str = "",
                      model: str = "") -> str:
    fields = {"model": model or "whisper-1", "response_format": "json"}
    return _multipart_asr(url or "https://api.openai.com/v1/audio/transcriptions",
                          wav_bytes, key, fields)


VOLC_KEY_FILE = HOME / ".zcode" / "tools" / "freefall-voice" / "volc_api_key.txt"
MEMORY_FILE = HOME / ".zcode" / "tools" / "freefall-voice" / "voice_memory.md"
TERMS_FILE = HOME / ".zcode" / "tools" / "freefall-voice" / "voice_terms.txt"
VOICE_CFG_FILE = HOME / ".zcode" / "tools" / "freefall-voice" / "voice_model.json"
TASK_CFG_FILE = HOME / ".zcode" / "tools" / "freefall-voice" / "task_model.json"
_SCRIPT_DIR = str(pathlib.Path(__file__).resolve().parent)
_TERM_SPLIT = re.compile(r"[，,、;；。!！?？\n\r\t]+|\.(?=\s|$)")

# (id, label, default endpoint, default model)
VOICE_PROTOCOLS = [
    ("volc-realtime", "火山流式 v3", "wss://openspeech.bytedance.com/api/v3/speech-to-text/realtime",
     "seed-asr-realtime-2.0"),
    ("deepseek-asr", "DeepSeek ASR", "https://api.deepseek.com/v1/tools/asr", ""),
    ("openai-asr", "OpenAI 兼容转写", "https://api.openai.com/v1/audio/transcriptions", "whisper-1"),
]
# (id, label, default API base URL, key env var for the Freefall planner)
TASK_PROTOCOLS = [
    ("openai-compatible", "OpenAI 兼容", "http://localhost:8000/v1", "OPENAI_COMPATIBLE_API_KEY"),
    ("deepseek", "DeepSeek 官方", "https://api.deepseek.com", "DEEPSEEK_API_KEY"),
    ("openai", "OpenAI", "https://api.openai.com/v1", "OPENAI_API_KEY"),
    ("anthropic", "Anthropic Claude", "https://api.anthropic.com/v1", "ANTHROPIC_API_KEY"),
    ("gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta", "GEMINI_API_KEY"),
    ("openrouter", "OpenRouter", "https://openrouter.ai/api/v1", "OPENROUTER_API_KEY"),
    ("ollama", "本地 Ollama", "http://localhost:11434/v1", "OLLAMA_API_KEY"),
]
_TASK_KEY_ENV = {p[0]: p[3] for p in TASK_PROTOCOLS}
TASK_DEFAULT_MODELS = {
    "openai-compatible": "", "deepseek": "deepseek-flash", "openai": "",
    "anthropic": "", "gemini": "", "openrouter": "", "ollama": "",
}


def deepseek_key() -> str:
    try:
        return str(json.loads(KEY_CONFIG.read_text(encoding="utf-8-sig")).get("api_key", "") or "")
    except Exception:
        return ""


def _read_cfg_json(path: pathlib.Path) -> dict:
    try:
        d = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}
    return d if isinstance(d, dict) else {}


def _default_voice_cfg() -> dict:
    return {"protocol": "volc-realtime", "base_url": VOICE_PROTOCOLS[0][2],
            "model": VOICE_PROTOCOLS[0][3], "api_key": "", "thinking": False}


def load_voice_model() -> dict:
    cfg = _default_voice_cfg()
    d = _read_cfg_json(VOICE_CFG_FILE)
    for k in ("protocol", "base_url", "model", "api_key"):
        if isinstance(d.get(k), str):
            cfg[k] = d[k]
    if "thinking" in d:
        cfg["thinking"] = bool(d["thinking"])
    if cfg["protocol"] not in {p[0] for p in VOICE_PROTOCOLS}:
        cfg["protocol"] = "volc-realtime"
    if not cfg["api_key"]:
        if cfg["protocol"] == "volc-realtime":
            try:
                cfg["api_key"] = VOLC_KEY_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                pass
        elif cfg["protocol"] == "deepseek-asr":
            cfg["api_key"] = deepseek_key()
    return cfg


def save_voice_model(cfg: dict) -> dict:
    out = _default_voice_cfg()
    for k in ("protocol", "base_url", "model"):
        if k in cfg:
            out[k] = str(cfg[k] or "").strip()
    out["api_key"] = str(cfg.get("api_key", "") or "").strip()
    out["thinking"] = bool(cfg.get("thinking", False))
    if out["protocol"] not in {p[0] for p in VOICE_PROTOCOLS}:
        out["protocol"] = "volc-realtime"
    try:
        VOICE_CFG_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"voice model saved: {out['protocol']}:{out['model']}")
    except OSError as exc:
        log(f"voice model save failed: {exc}")
    return out


def _default_task_cfg() -> dict:
    return {"protocol": "deepseek", "base_url": "https://api.deepseek.com",
            "model": "deepseek-flash", "api_key": "", "thinking": False}


def load_task_model() -> dict:
    cfg = _default_task_cfg()
    d = _read_cfg_json(TASK_CFG_FILE)
    for k in ("protocol", "base_url", "model", "api_key"):
        if isinstance(d.get(k), str):
            cfg[k] = d[k]
    if "thinking" in d:
        cfg["thinking"] = bool(d["thinking"])
    if cfg["protocol"] not in _TASK_KEY_ENV:
        cfg["protocol"] = "deepseek"
    if not cfg["api_key"]:
        cfg["api_key"] = deepseek_key() if cfg["protocol"] == "deepseek" else ""
    return cfg


def save_task_model(cfg: dict) -> dict:
    out = _default_task_cfg()
    for k in ("protocol", "base_url", "model"):
        if k in cfg:
            out[k] = str(cfg[k] or "").strip()
    out["api_key"] = str(cfg.get("api_key", "") or "").strip()
    out["thinking"] = bool(cfg.get("thinking", False))
    if out["protocol"] not in _TASK_KEY_ENV:
        out["protocol"] = "deepseek"
    try:
        TASK_CFG_FILE.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"task model saved: {out['protocol']}:{out['model']} thinking={out['thinking']}")
    except OSError as exc:
        log(f"task model save failed: {exc}")
    return out


def parse_voice_terms(text: str) -> list[str]:
    """User's voice-specialisation text -> unique hotword list.
    Splits on punctuation and newlines (spaces inside a term are kept)."""
    out: list[str] = []
    seen: set[str] = set()
    for part in _TERM_SPLIT.split(text or ""):
        t = " ".join(part.split()).strip(" \"'“”‘’")
        t = re.sub(r"^[-•·*]\s*", "", t).strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t[:40])
        if len(out) >= 300:
            break
    return out


def load_voice_terms() -> list[str]:
    """Saved terms are one per line; keep internal punctuation (Node.js, 3.5)."""
    try:
        raw = TERMS_FILE.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for ln in raw.splitlines():
        t = " ".join(ln.split()).strip(" \"'“”‘’")
        t = re.sub(r"^[-•·*]\s*", "", t).strip()
        if not t or t in seen:
            continue
        seen.add(t)
        out.append(t[:40])
        if len(out) >= 300:
            break
    return out


def _write_terms(terms: list[str]) -> list[str]:
    try:
        TERMS_FILE.parent.mkdir(parents=True, exist_ok=True)
        TERMS_FILE.write_text("\n".join(terms) + ("\n" if terms else ""), encoding="utf-8")
    except OSError as exc:
        log(f"voice terms save failed: {exc}")
    return terms


def save_voice_terms(text: str) -> list[str]:
    terms = parse_voice_terms(text)
    _write_terms(terms)
    log(f"voice terms saved: {len(terms)}")
    return terms


def update_voice_term(index: int, text: str) -> list[str]:
    terms = load_voice_terms()
    new = " ".join(str(text or "").split()).strip(" \"'“”‘’")
    new = re.sub(r"^[-•·*]\s*", "", new).strip()[:40]
    if 0 <= index < len(terms) and new:
        terms[index] = new
        _write_terms(terms)
        log(f"voice term updated #{index + 1}")
    return load_voice_terms()


def delete_voice_term(index: int) -> list[str]:
    terms = load_voice_terms()
    if 0 <= index < len(terms):
        terms.pop(index)
        _write_terms(terms)
        log(f"voice term deleted #{index + 1}")
    return load_voice_terms()


def _memory_lines_and_rules() -> tuple[list[str], list[int]]:
    try:
        raw = MEMORY_FILE.read_text(encoding="utf-8-sig")
    except OSError:
        return [], []
    lines = raw.splitlines()
    m = re.search(r"^##\s*规则\s*$", raw, re.M)
    start = len(raw[:m.end()].splitlines()) if m else 0
    idxs: list[int] = []
    for i in range(start, len(lines)):
        s = lines[i].strip()
        if re.match(r"^##\s+", s):
            break
        if s.startswith("-"):
            idxs.append(i)
    return lines, idxs


def list_memory_rules() -> list[str]:
    lines, idxs = _memory_lines_and_rules()
    return [lines[i].strip()[1:].strip() for i in idxs]


def _write_memory_lines(lines: list[str]) -> None:
    try:
        MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        MEMORY_FILE.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")
    except OSError as exc:
        log(f"memory rule save failed: {exc}")


def update_memory_rule(index: int, text: str) -> list[str]:
    new = " ".join(str(text or "").split()).strip()
    if not new:
        return list_memory_rules()
    if has_pixel_coords(new):
        log(f"memory rule update rejected (screenshot pixel coords): #{index + 1}")
        raise ValueError("规则里别写截图/像素坐标，请改用 0–1000 网格坐标")
    lines, idxs = _memory_lines_and_rules()
    if 0 <= index < len(idxs):
        lines[idxs[index]] = "- " + new
        _write_memory_lines(lines)
        log(f"memory rule updated #{index + 1}")
    return list_memory_rules()


def delete_memory_rule(index: int) -> list[str]:
    lines, idxs = _memory_lines_and_rules()
    if 0 <= index < len(idxs):
        del lines[idxs[index]]
        _write_memory_lines(lines)
        log(f"memory rule deleted #{index + 1}")
    return list_memory_rules()


def count_memory_rules() -> int:
    return len(list_memory_rules())


def remember_rules(text: str) -> int:
    """Settings-panel operation memory: append each non-empty line to
    voice_memory.md as a rule bullet."""
    items: list[str] = []
    for ln in str(text or "").splitlines():
        s = " ".join(ln.split()).strip()
        s = re.sub(r"^[-•·*]\s*", "", s).strip()
        if s:
            items.append(s)
    if any(has_pixel_coords(s) for s in items):
        log("memory settings rejected: screenshot pixel coords in rule")
        raise ValueError("规则里别写截图/像素坐标，请改用 0–1000 网格坐标")
    n = 0
    for s in items:
        append_memory(s)
        n += 1
    if n:
        log(f"memory settings appended {n} rule(s)")
    return n


def read_memory() -> str:
    """Bottom-level operating memory: prepended to every task prompt."""
    try:
        raw = MEMORY_FILE.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    m = re.search(r"^##\s*规则\s*$", raw, re.M)
    body = raw[m.end():] if m else raw
    body = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#")).strip()
    return body[:8000]


def compose_task(text: str) -> str:
    mem = read_memory()
    if not mem:
        return text
    return ("【底层记忆｜与本次任务有关时必须遵守的操作习惯】\n" + mem +
            "\n\n【用户指令】\n" + text)


LIVE_PROGRESS_HINT = (
    "\n\n【界面播报】每做一步动作前，先单独写一行 say 播报你正在做什么："
    "以「正在」开头、不超过 12 个字，说清具体对象，"
    "例如 say \"正在打开 Edge\"、say \"正在定位收藏夹\"；然后再写动作命令行。"
    "这行只是给界面看的进度，最后仍用 done 总结。"
    "\n【防重复】启动应用或打开网页前先看当前屏幕/任务栏：如果它已经打开，就直接切换过去，"
    "禁止再次启动同一个应用/浏览器窗口；需要新开应用时优先点击任务栏上已有的图标"
    "（例如屏幕左下角 Win 图标右边紧挨着的 Edge 图标），不要动辄用 Win 搜索；"
    "动作后先等 2–3 秒让界面加载完再判断，没明确失败不要重发同一组操作。"
    "\n【坐标】click / inspect 坐标一律用 0–1000 网格（当前屏幕比例×1000），不是 1280×720 截图像素；"
    "图标位置会随屏幕分辨率、缩放比例、任务栏排布变化，先看当前屏幕按图标外观实时确认位置再点，不要凭记忆里的旧坐标硬点；"
    "拿不准就 inspect 放大任务栏/托盘/文字附近一小块（宽 ≤160 格）。"
    "\n【放大图网格】inspect 的放大图自带 0–1000 网格刻度：顶部红色数字是网格 x，左侧蓝色数字是网格 y，细线对齐刻度；"
    "直接读出目标中心落在哪两个刻度之间，估出 x,y 再 click（不要凭整屏目测猜，也不要按放大图比例自己换算）。"
    "click 后 wait 2000 验证：屏幕没变化/没切出目标，说明点偏了——重新 inspect 读刻度再点，绝对不要重复同一个坐标。"
    "\n【UIA 元素】每轮提示词的 Elements 列表是当前前台窗口 + 任务栏/托盘的控件（名字精确；@x,y 是 0–1000 网格中心坐标）："
    "点有名字的按钮/选项卡/菜单项/链接（如 PPT 的「开始」「插入」「绘图」、任务栏/托盘的「微信」「Microsoft Edge 已固定」「开始」、"
    "「显示隐藏的图标」）时，先在 Elements 里找同名或包含目标的项，直接用它的 @x,y 写 click x y，不要凭截图目测；"
    "role 为 text 的行只是可见文字不要直接点；托盘隐藏图标没列出就先点「显示隐藏的图标」展开，看下一轮列表。"
    "Elements 里找不到或名字对不上，再用 inspect 放大读刻度；列表是当前轮快照，动作后界面变了以下一轮列表和截图为准。"
    "\n【剪贴板输数据】要把数据表批量输进任意应用（Prism/Excel）：先用一行 clipboard \"文件名\" "
    "（优先在桌面/文档/下载里找该 csv/tsv/txt，CSV 自动转制表符）把本地文件放进剪贴板，"
    "再 click 目标表格第一格 → wait 300 → press ctrl+v → wait 800 → 看截图核对；"
    "禁止用 type 逐格输入长数据（容易错位）；文件名用正斜杠或只写文件名，xlsx 先另存为 CSV。"
    "\n【Win 搜索/地址栏】用 Win 搜索打开应用时：press win 后先 wait 700，再 type 应用名，wait 900，"
    "再 press return，wait 3000；不要连着重发，不要反复 Alt+Tab 试图切窗口。"
    "如果记忆里给了网址：用 Ctrl+L 聚焦地址栏，输入完整网址回车打开，再在页面上操作。"
)


_MEMORY_CMDS = ("记住规则", "底层记忆", "记到记忆", "记入记忆", "记到备忘录", "以后记住")


_MEM_RULE_TARGET = r"(?:(?:底层)?(?:记忆|设定|规则|备忘录)|操作记忆)"
_MEM_RULE_VERB = (r"(?:加入|加到|加进|添加至|添加到|写到|写进|写入|记到|记入|记进|"
                  r"存到|存进|放到|放进|固化到|固化进|固化)")


def _clean_memory_text(s: str) -> str:
    s = str(s or "").strip(" \u3000：:，,。.!！;；\"'“”‘’「」『』")
    s = re.sub(r"^(?:请|麻烦)?(?:你)?(?:帮我)?(?:把|将)?\s*", "", s)
    s = re.sub(r"(?:请|麻烦)?(?:你)?(?:记住|记下|记一下)(?:这个|这些|这条|这条)?"
               r"(?:页面|操作|规则|设置)?[，,。.]?", "", s)
    s = " ".join(s.split()).strip(" \u3000：:，,。.!！;；\"'“”‘’「」『』")
    return s[:400]


_PIXEL_CTX_RE = re.compile(
    r"截图|截屏|像素|\bpixels?\b|\bpx\b|1280\s*[×xX*]\s*720|1920\s*[×xX*]\s*1080",
    re.I)
_COORD_PAIR_RE = re.compile(
    r"[xX]\s*[=:：]\s*\d{1,4}\D{1,6}[yY]\s*[=:：]\s*\d{1,4}"
    r"|[（(]\s*\d{1,4}\s*[,，]\s*\d{1,4}\s*[)）]"
    r"|\d{1,4}\s*[,，]\s*\d{1,4}")


def has_pixel_coords(text: str) -> bool:
    """True when a rule carries screenshot/pixel coordinates (not 0-1000 grid).

    Rules written to voice_memory.md must only use the 0-1000 grid that
    Freefall's click/inspect parse; screenshot pixel numbers caused
    click 45 707 to land mid-screen instead of on the taskbar Edge icon."""
    s = str(text or "")
    return bool(_PIXEL_CTX_RE.search(s) and _COORD_PAIR_RE.search(s))


def memory_command(text: str) -> str | None:
    """If the utterance is a 'remember this rule' command, return its content
    ('' when empty); otherwise None. Accepts the short prefixes and natural
    phrases such as '把XXX加入底层记忆' / 'XXX写进底层设定'."""
    t = " ".join(str(text or "").split()).strip()
    for p in _MEMORY_CMDS:
        if t.startswith(p):
            return _clean_memory_text(t[len(p):].strip(" \u3000：:，,。.\n"))
    # 把/将 X 加入/写入/固化到 底层记忆/设定/操作记忆
    m = re.search(rf"(?:请|麻烦)?(?:你)?(?:帮我)?(?:把|将)\s*(.+?)\s*{_MEM_RULE_VERB}\s*{_MEM_RULE_TARGET}\s*[。.!！]?$", t)
    if m:
        return _clean_memory_text(m.group(1))
    # X，写进/加入底层记忆（结尾标记；前面整句是规则）
    m = re.search(rf"^(.+?)[，,。.!！]?\s*(?:这(?:个|些|条)?|以上)?\s*{_MEM_RULE_VERB}\s*{_MEM_RULE_TARGET}\s*[。.!！]?$", t)
    if m:
        return _clean_memory_text(m.group(1))
    # 固化/记住这个底层记忆，后面跟规则内容
    m = re.search(rf"(?:固化|记住|记下|保留|保存|记录|写进|写入|存入)\s*(?:一下)?\s*(?:这个|这条|这些)?\s*(?:底层记忆|底层设定|操作记忆|底层规则|备忘录|记忆)\s*[，,：:。]\s*(.+)$", t)
    if m:
        return _clean_memory_text(m.group(1))
    # 记住：/记住规则： 里带冒号的说法
    m = re.search(r"(?:请|麻烦)?(?:你)?(?:帮我)?(?:记住|记下|记一下)\s*[：:]\s*(.+)$", t)
    if m:
        return _clean_memory_text(m.group(1))
    # 兜底：语句提到底层记忆/底层设定/操作记忆且带记忆类动词（结构不规则）
    if (re.search(r"底层记忆|底层设定|操作记忆|底层规则|备忘录", t)
            and re.search(r"记住|记下|固化|写入|写进|记到|记入|保存|加进|加入", t)):
        s = re.sub(r"(?:请|麻烦)?(?:你)?(?:帮我)?(?:记住|记下|记一下|固化|保存|写入|写进|记到|记入)"
                   r"\s*(?:这个|这条|这些)?\s*(?:(?:底层)?(?:记忆|设定|规则|备忘录)|操作记忆)?", "", t)
        return _clean_memory_text(s)
    return None


def append_memory(content: str) -> bool:
    content = " ".join(content.split())
    if not content:
        return False
    if has_pixel_coords(content):
        log(f"memory rejected (screenshot pixel coords): {content[:100]!r}")
        raise ValueError("规则里别写截图/像素坐标，请改用 0–1000 网格坐标")
    MEMORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(MEMORY_FILE, "a", encoding="utf-8") as fh:
            fh.write(f"\n- {content}\n")
        return True
    except OSError as exc:
        log(f"memory append failed: {exc}")
        return False


def volc_transcribe(wav_bytes: bytes) -> str:
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import volc_asr
    cfg = load_voice_model()
    key = cfg["api_key"]
    if not key:
        try:
            key = VOLC_KEY_FILE.read_text(encoding="utf-8").strip()
        except OSError:
            key = ""
    if not key:
        raise RuntimeError("volc api key is empty")
    return volc_asr.transcribe(wav_bytes, key, timeout=25.0, keywords=load_voice_terms(),
                               model=cfg["model"] or None, url=cfg["base_url"] or None)


def transcribe(wav_bytes: bytes) -> str:
    """Voice-to-text via the configured 语音模型配置 (default: Volcengine
    Doubao streaming ASR 2.0, falling back to DeepSeek ASR).
    FREEFALL_ASR=deepseek forces the legacy DeepSeek backend."""
    if os.environ.get("FREEFALL_ASR", "").lower() == "deepseek":
        return deepseek_transcribe(wav_bytes)
    cfg = load_voice_model()
    proto = cfg["protocol"]
    if proto == "openai-asr":
        return openai_transcribe(wav_bytes, cfg["base_url"], cfg["api_key"], cfg["model"])
    if proto == "deepseek-asr":
        return deepseek_transcribe(wav_bytes, url=cfg["base_url"], key=cfg["api_key"] or None,
                                   model=cfg["model"] or None)
    try:
        return volc_transcribe(wav_bytes)
    except Exception as exc:
        log(f"volc ASR failed ({type(exc).__name__}: {exc}); falling back to DeepSeek ASR")
        return deepseek_transcribe(wav_bytes)


# --------------------------------------------------------------------------- Freefall bridge

def foreground_process() -> str | None:
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return None
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return None
    handle = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wt.DWORD(1024)
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return None
        return pathlib.PureWindowsPath(buf.value).stem
    finally:
        kernel32.CloseHandle(handle)


def target_app() -> str | None:
    if FIXED_APP:
        return FIXED_APP
    if PRIVATE_FOREGROUND:
        app = foreground_process()
        if app and app.lower() in SKIP_AS_TARGET:
            return None
        return app
    return None


def ensure_brain() -> None:
    try:
        ctl = json.loads(CONTROL.read_text(encoding="utf-8"))
        with socket.create_connection(("127.0.0.1", int(ctl["port"])), timeout=1):
            return
    except Exception:
        pass
    try:
        subprocess.run([sys.executable, str(START_BRAIN)], timeout=45,
                       capture_output=True, creationflags=CREATE_NO_WINDOW)
    except Exception as exc:
        log(f"start brain failed: {type(exc).__name__}: {exc}")


def brain_control(request: dict, timeout: float = 3.0) -> dict | None:
    """Send one op to the running brain's loopback control port (op stop, ...)."""
    try:
        ctl = json.loads(CONTROL.read_text(encoding="utf-8"))
        payload = dict(request, token=ctl.get("token"))
        with socket.create_connection(("127.0.0.1", int(ctl["port"])), timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            buf = b""
            while not buf.endswith(b"\n"):
                chunk = sock.recv(65536)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf.decode("utf-8", "replace")) if buf.strip() else None
    except Exception as exc:
        log(f"brain control failed: {type(exc).__name__}: {exc}")
        return None


_PROGRESS_SAY = re.compile(r"^(正在|马上|准备|先)")


def spoken_summary(out: str) -> str:
    says = []
    for ln in out.splitlines():
        t = ln.strip()
        if t.startswith("say:") and len(t) > 4:
            txt = t[4:].strip().strip('"').strip()
            if txt and not _PROGRESS_SAY.match(txt):
                says.append(txt)
    return says[-1] if says else ""


def use_private_client() -> bool:
    """True when the task should run through the Windows client in Private
    mode (one app). Default is the global whole-screen live CLI."""
    return bool(FIXED_APP) or PRIVATE_FOREGROUND


_DIRECT_HOSTS = ("api.deepseek.com",)


def ensure_direct_env(env) -> None:
    """Bypass the Windows system proxy for DeepSeek only.

    httpx/urllib's trust_env picks up the IE/registry proxy
    (127.0.0.1:7897 here), which drops TLS to api.deepseek.com with
    UNEXPECTED_EOF; adding the host to NO_PROXY makes httpx connect
    directly without changing system-wide proxy settings."""
    for key in ("NO_PROXY", "no_proxy"):
        cur = str(env.get(key, "") or "")
        parts = [p.strip() for p in cur.split(",") if p.strip()]
        for host in _DIRECT_HOSTS:
            if host not in parts:
                parts.append(host)
        env[key] = ",".join(parts)


def live_env() -> dict:
    env = os.environ.copy()
    ensure_direct_env(env)
    cfg = load_task_model()
    proto = cfg["protocol"]
    model = cfg["model"].strip()
    base = cfg["base_url"].strip()
    key = cfg["api_key"].strip()
    if proto == "deepseek" and not key:
        key = deepseek_key()
    if model:
        env["FREEFALL_PROVIDER"] = f"{proto}:{model}"
    if base:
        env[f"FREEFALL_{proto.upper().replace('-', '_')}_BASE_URL"] = base
    if key:
        env[_TASK_KEY_ENV.get(proto, "OPENAI_COMPATIBLE_API_KEY")] = key
    # 思考关：Freefall 只对 OpenAI 兼容 / Ollama / LM Studio / vLLM 发 reasoning_effort。
    if cfg.get("thinking"):
        env.pop("FREEFALL_REASONING_EFFORT", None)
    else:
        env["FREEFALL_REASONING_EFFORT"] = "none"
    # Isolated data folder: the live CLI gets its own tasks.sqlite, so runs
    # never see each other's queued tasks or pollute the brain's task list.
    env["FREEFALL_DATA_DIR"] = str(RUNS_DIR / "data")
    return env


def reset_live_store() -> None:
    data = RUNS_DIR / "data"
    data.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm", "-journal"):
        try:
            (data / ("tasks.sqlite" + suffix)).unlink()
        except OSError:
            pass


def live_command(text: str) -> list[str]:
    launcher = pathlib.Path(_SCRIPT_DIR) / "freefall_patched.py"
    entry = [str(launcher)] if launcher.exists() else ["-m", "freefall.cli"]
    return [
        str(FREEFALL_PYTHON), "-I", "-B", "-X", "utf8", *entry, "run",
        "--live", "--yes-live", "--no-confirm", "--text", text, "--max-turns", "10",
        "--runs-dir", str(RUNS_DIR / "runs"),
    ]


def client_command(text: str, app: str) -> list[str]:
    return [str(CLIENT), "--text", text, "--mode", "background", "--private", app]


def _keys_down() -> list[int]:
    """Tracked keys/buttons that currently read as logically down."""
    try:
        u = ctypes.WinDLL("user32")
        return [vk for vk in _TRACKED_VKS if u.GetAsyncKeyState(vk) & 0x8000]
    except Exception:
        return []


def release_inputs(verify: bool = True) -> list[int]:
    """Safety net after killing a live run: send KEYUP for modifiers and UP
    (never DOWN) for the three mouse buttons. Returns the tracked keys that
    still read down afterwards (normally [] unless the user is physically
    holding something at this instant)."""
    def _send() -> None:
        u = ctypes.WinDLL("user32")
        for vk in MODIFIER_VKS:
            u.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
        for flag in MOUSE_UP_FLAGS:
            u.mouse_event(flag, 0, 0, 0, 0)

    try:
        _send()
    except Exception:
        pass
    if not verify:
        return []
    time.sleep(0.03)
    still = _keys_down()
    if still:
        # One retry: covers a late synthetic event from a dying child.
        try:
            _send()
        except Exception:
            pass
        time.sleep(0.05)
        still = _keys_down()
    if still:
        log("release_inputs: still down after release: " + ",".join(f"0x{vk:02X}" for vk in still))
    return still


def spawn_task(text: str) -> tuple[subprocess.Popen, str, str]:
    """Start one task. Returns (proc, backend, label)."""
    if use_private_client():
        app = target_app()
        if app and app.lower() in DENY_AS_TARGET:
            raise ValueError(f"skipped: foreground app '{app}' is not a Private-mode target")
        ensure_brain()
        if app:
            cmd = client_command(text, app)
        else:
            cmd = [str(CLIENT), "--text", text, "--mode", "background"]
        env = None
        cwd = None
        backend = "client"
        label = f"private[{app}]"
    else:
        RUNS_DIR.mkdir(parents=True, exist_ok=True)
        reset_live_store()
        cmd = live_command(text + LIVE_PROGRESS_HINT)
        env = live_env()
        cwd = str(RUNS_DIR)
        backend = "live"
        label = "global"
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd,
        creationflags=CREATE_NO_WINDOW,
    )
    return proc, backend, label


def act_on_sync(text: str) -> str:
    """Synchronous one-shot path used by --once."""
    try:
        proc, backend, label = spawn_task(compose_task(text))
    except ValueError as exc:
        log(str(exc))
        return ""
    except Exception as exc:
        log(f"client error: {type(exc).__name__}: {exc}")
        return ""
    try:
        out, _ = proc.communicate(timeout=300)
    except subprocess.TimeoutExpired:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=3)
        except Exception:
            proc.kill()
            out = ""
    out = out or ""
    log(f"result[{label}]: " + " | ".join(out.strip().splitlines()[-3:])[:700])
    return out


# --------------------------------------------------------------------------- live-output parsing (capsule)

_TS = re.compile(r"^\[\s*[\d.]+\]\s*")
_VERBS = {
    "click": "点击", "type": "输入", "press": "按键", "drag": "拖动", "scroll": "滚动",
    "move": "移动", "wait": "等待", "open": "打开", "goto": "打开", "key": "按键",
    "insert": "插入", "select": "选择", "inspect": "查看", "right": "右击", "double": "双击",
    "hover": "悬停", "refresh": "刷新", "back": "后退", "zoom": "缩放", "close": "关闭",
    "launch": "启动", "find": "查找", "copy": "复制", "paste": "粘贴",
}


def _unquote(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        s = s[1:-1]
    return s.replace('\\"', '"').replace("\\n", " ").strip()


def humanize_cmd(cmd: str) -> str:
    """One live CLI command -> a short Chinese phrase for the capsule HUD."""
    s = " ".join(cmd.strip().split())
    m = re.match(r"([A-Za-z_]+)\b\s*(.*)", s, re.S)
    if not m:
        return s[:24]
    verb, rest = m.group(1).lower(), m.group(2).strip()
    if verb == "type":
        t = _unquote(rest)[:10]
        return ("输入「" + t + "」") if t else "输入文字"
    if verb == "press" and rest:
        return ("按 " + rest)[:20]
    if verb == "open" and rest:
        return ("打开 " + _unquote(rest))[:20]
    if verb in ("click", "double", "move"):
        mm = re.match(r"(\d+)[ ,]+(\d+)\s*(.*)", rest)
        if mm:
            btn = mm.group(3).lower()
            if verb == "click":
                word = "右击" if "right" in btn else ("中键点击" if "middle" in btn else "点击")
            elif verb == "double":
                word = "双击"
            else:
                word = "移动鼠标到"
            return f"{word} {mm.group(1)},{mm.group(2)}"
        return {"click": "点击", "double": "双击", "move": "移动鼠标"}[verb]
    if verb == "scroll":
        return "滚动页面"
    if verb == "drag":
        return "拖动"
    if verb == "wait":
        return "等画面稳定"
    if verb == "inspect":
        return "细看屏幕局部"
    if verb == "hold":
        return ("按住 " + rest)[:14] if rest else "按住"
    if verb == "release":
        return "松开"
    if verb == "point":
        return "指向目标"
    if verb == "copy":
        return "截取画面局部"
    if verb == "clipboard":
        return "文件数据放进剪贴板"
    if verb.startswith("el_"):
        return "操作界面元素"
    zh = _VERBS.get(verb)
    if not zh:
        return s[:24]
    return (zh + (" " + rest[:12] if rest else ""))[:24]


# --------------------------------------------------------------------------- daemon

class VoiceDaemon:
    def __init__(self) -> None:
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.capsule: Capsule | None = None
        self.engine: Recorder | None = None
        self.rec: Recorder | None = None
        self.rec_t0 = 0.0
        self.armed = False
        self.held = False
        self.task_proc: subprocess.Popen | None = None
        self.task_gen = 0
        self.task_text = ""
        self.task_backend = ""
        self.task_label = ""
        self.task_stopped = False
        self.task_t0 = 0.0
        self.goal = ""
        self.asr_pending = 0
        self.drop_asr = 0
        self.stream_sid = 0
        self.asr_stream = None
        self.rec_sent = 0
        self.stream_had_final = False
        self.release_pcm: bytes | None = None
        self.release_deadline = 0.0
        self.short_tap_deadline = 0.0
        self.hide_at = 0.0
        self.snap: dict = self._blank_snap()
        self.task_actions: list[str] = []
        self.last_run: dict | None = None
        self.task_history: list[dict] = []
        self.voice_interrupted = False
        self.history: list[tuple[str, str]] = []
        self.ai_progress_t = 0.0  # last model-authored "正在…" progress line
        self._stuck_since: dict[int, float] = {}
        self._last_guard = 0.0

    # ---- capsule snapshot helpers
    @staticmethod
    def _blank_snap() -> dict:
        return {"state": None, "heard": "", "reply": "", "action": "", "progress": "", "step": 0, "t0": None,
                "final": None, "toggle": None, "history": []}

    def ui(self, **kw) -> None:
        self.snap.update(kw)
        st = kw.get("state")
        if st and st != "running":
            self.snap["progress"] = ""
        if self._task_active():
            self.snap["toggle"] = "stop"
        elif self.goal and self.snap.get("state") in ("paused", "stopped"):
            self.snap["toggle"] = "resume"
        else:
            self.snap["toggle"] = None
        self.snap["history"] = [[t, txt] for t, txt in self.history[-10:][::-1]]
        if self.capsule is not None:
            self.capsule.render(self.snap)

    def ui_reset(self, **kw) -> None:
        self.snap = self._blank_snap()
        self.ui(**kw)

    def ui_hide(self) -> None:
        self.snap = self._blank_snap()
        if self.capsule is not None:
            self.capsule.render(None)

    def _terminal(self, state: str, reply: str | None = None) -> None:
        self.voice_interrupted = False
        now = time.monotonic()
        t0 = self.snap.get("t0") or now
        kw = {"state": state, "final": max(0.0, now - t0), "action": "", "progress": "", "step": 0}
        if reply is not None:
            kw["reply"] = reply
        self.ui(**kw)
        self.hide_at = now + (12.0 if (state == "stopped" and self.goal) else 4.5)

    # ---- recording
    def _task_active(self) -> bool:
        return self.task_proc is not None and self.task_proc.poll() is None

    def _remember_run(self, state: str) -> None:
        if not (self.goal or self.task_text):
            return
        self.last_run = {
            "goal": self.goal or self.task_text,
            "actions": list(self.task_actions[-6:]),
            "reply": (self.snap.get("reply") or "")[:200],
            "t": time.monotonic(),
            "state": state,
        }

    def _prune_task_history(self) -> None:
        # Count-capped only: keep the newest TASK_HISTORY_MAX tasks; no
        # time-based expiry (older records survive if fewer than MAX exist).
        self.task_history = self.task_history[-TASK_HISTORY_MAX:]

    def _record_task_history(self, state: str) -> None:
        """Append one completed task to the rolling short-term task memory (max TASK_HISTORY_MAX)."""
        goal = " ".join(str(self.goal or self.task_text or "").split())
        if not goal:
            return
        self._prune_task_history()
        rec = {
            "wall": time.strftime("%H:%M"),
            "mono": time.monotonic(),
            "goal": goal[:180],
            "actions": [str(a)[:60] for a in self.task_actions[-6:]],
            "reply": " ".join(str(self.snap.get("reply") or "").split())[:140],
            "state": state,
        }
        self.task_history.append(rec)
        self.task_history = self.task_history[-TASK_HISTORY_MAX:]
        log(f"task history +{state}: {rec['goal'][:50]!r} (total {len(self.task_history)})")

    def _task_history_block(self) -> str:
        """Prompt block: newest TASK_HISTORY_MAX tasks (oldest dropped only when over the cap)."""
        self._prune_task_history()
        if not self.task_history:
            return ""
        lines = []
        for r in self.task_history:
            line = f"- {r.get('wall', '')} 用户任务：{r.get('goal', '')}"
            acts = "、".join(r.get("actions") or [])
            if acts:
                line += f"；动作：{acts}"
            if r.get("reply"):
                line += f"；结果：{r['reply']}"
            lines.append(line[:220])
        head = (f"【最近任务记忆｜最近 {TASK_HISTORY_MAX} 条任务（按条数滚动，"
                f"超过 {TASK_HISTORY_MAX} 条才淘汰最旧的）；与当前指令无关就忽略】")
        return chr(10).join([head] + lines)
    def on_key(self, action: str) -> None:
        if action == "down" and self.capsule is not None and getattr(self.capsule, "settings_open", lambda: False)():
            return  # 正在设置面板里打字/点按钮，不触发语音
        if action == "down":
            if self.rec is None:
                if self.engine is None:
                    engine = Recorder()
                    if engine.open():
                        self.engine = engine
                if self.engine is not None and self.engine.start():
                    self.voice_interrupted = False
                    if self._task_active():
                        # The moment the user presses to talk, pause the running
                        # task and listen for the new/correcting instruction.
                        self._remember_run("paused")
                        self.stop_current("voice interrupt")
                        self.task_gen += 1
                        self.task_proc = None
                        self.task_stopped = False
                        self.voice_interrupted = True
                        log("voice interrupt: paused live task, listening...")
                    self.rec = self.engine
                    self.short_tap_deadline = 0.0
                    self.rec_t0 = time.monotonic()
                    self.held = True
                    self.armed = False
                    self.rec_sent = 0
                    self.stream_had_final = False
                    self.release_pcm = None
                    self.release_deadline = 0.0
                    self.hide_at = 0.0
                    self.ui_reset(state="listening", t0=self.rec_t0)
                    self.start_asr_stream()
                else:
                    log("mic unavailable")
                    beep(300, 200)
        elif action == "up":
            self.held = False

    def tick_recording(self) -> None:
        rec = self.rec
        if rec is None:
            return
        # Feed new PCM into the streaming ASR session as it is captured.
        if self.asr_stream is not None and len(rec.buf) > self.rec_sent:
            try:
                chunk = bytes(rec.buf[self.rec_sent:])
                self.rec_sent = len(rec.buf)
                self.asr_stream.send_pcm(chunk)
            except Exception:
                pass
        if not self.armed:
            if rec.first.is_set():
                self.armed = True
                beep(988, 70)
                log("recording...")
            elif time.monotonic() - self.rec_t0 > 4.0:
                rec.stop()
                self.rec = None
                self.held = False
                log("mic gave no audio")
                beep(300, 200)
                self.abort_stream()
                self._terminal("error", "麦克风没有声音")
                return
        if not self.held or time.monotonic() - self.rec_t0 > MAX_SECONDS:
            pcm = rec.stop()
            secs = len(pcm) / 2 / RATE
            self.rec = None
            self.held = False
            self.armed = False
            if secs < MIN_SECONDS:
                log(f"too short ({secs:.2f}s)")
                self.abort_stream()
                # Give a second quick tap a moment to arrive as a double-click
                # before reporting "太短了"; doubletap cancels clears this.
                self.short_tap_deadline = time.monotonic() + 0.42
                return
            log(f"clip {secs:.1f}s")
            if self.asr_stream is not None:
                try:
                    if len(pcm) > self.rec_sent:
                        self.asr_stream.send_pcm(bytes(pcm[self.rec_sent:]))
                    self.asr_stream.finish()
                except Exception:
                    pass
                if not self.stream_had_final:
                    self.release_pcm = pcm
                    self.release_deadline = time.monotonic() + 2.5
                if self.snap.get("state") in ("listening", None):
                    self.ui(state="transcribing")
            else:
                self.asr_pending += 1
                self.ui(state="transcribing")
                threading.Thread(target=self._asr_thread, args=(pcm,), daemon=True).start()

    def _asr_thread(self, pcm: bytes) -> None:
        try:
            text = transcribe(pcm_to_wav(pcm))
            self.events.put(("asr", text, None))
        except Exception as exc:
            self.events.put(("asr", None, f"{type(exc).__name__}: {exc}"))

    # ---- streaming ASR (Volcengine VAD): partials live, action on sentence end
    def start_asr_stream(self) -> None:
        self.asr_stream = None
        cfg = load_voice_model()
        if cfg["protocol"] != "volc-realtime":
            return  # 其他协议只有松手后整句识别
        key = cfg["api_key"]
        if not key:
            try:
                key = VOLC_KEY_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                key = ""
        if not key:
            return
        if _SCRIPT_DIR not in sys.path:
            sys.path.insert(0, _SCRIPT_DIR)
        try:
            import volc_asr
            self.stream_sid += 1
            self.asr_stream = volc_asr.VolcStream(key, self.events, self.stream_sid,
                                                  silence_ms=ASR_SILENCE_MS, keywords=load_voice_terms(),
                                                  model=cfg["model"] or None, url=cfg["base_url"] or None)
        except Exception as exc:
            log(f"asr stream start failed: {type(exc).__name__}: {exc}")
            self.asr_stream = None

    def abort_stream(self) -> None:
        s = self.asr_stream
        self.asr_stream = None
        self.release_pcm = None
        self.release_deadline = 0.0
        self.stream_sid += 1  # ignore any later events from the old stream
        if s is not None:
            try:
                s.abort()
            except Exception:
                pass

    def fallback_batch(self) -> None:
        pcm = self.release_pcm
        self.release_pcm = None
        self.release_deadline = 0.0
        if not pcm:
            return
        log("stream gave no final; falling back to batch ASR")
        self.asr_pending += 1
        self.ui(state="transcribing")
        threading.Thread(target=self._asr_thread, args=(pcm,), daemon=True).start()

    def on_stream_final(self, text: str) -> None:
        self.release_pcm = None
        self.release_deadline = 0.0
        self.stream_had_final = True
        text = (text or "").strip()
        if not text:
            log("ASR empty (stream)")
            beep(300, 200)
            if not self._task_active() and self.snap.get("state") in ("listening", "transcribing"):
                self._terminal("stopped", "没听清，再说一次")
            return
        self.handle_utterance(text)

    # ---- transcription result -> stop / steer / launch
    def on_asr(self, text: str | None, err: str | None) -> None:
        if self.drop_asr > 0:
            self.drop_asr -= 1
            return
        self.asr_pending = max(0, self.asr_pending - 1)
        if err:
            log(f"ASR failed: {err}")
            beep(300, 200)
            self._terminal("error", "语音识别失败，请重试")
            return
        text = (text or "").strip()
        if not text:
            log("ASR empty")
            beep(300, 200)
            self._terminal("stopped", "没听清，再说一次")
            return
        self.handle_utterance(text)

    def handle_utterance(self, text: str) -> None:
        """Act on one finished transcript: stop word / continue / steer / new task."""
        text = (text or "").strip()
        if not text:
            return
        log(f"heard: {text}")
        self.history.append((time.strftime("%H:%M"), text))
        self.history = self.history[-20:]
        self.ui(heard=text)
        if NO_ACT:
            self._terminal("done", "只转写（--no-act）")
            return
        mem_text = memory_command(text)
        if mem_text is not None:
            if mem_text:
                if has_pixel_coords(mem_text):
                    log(f"memory append rejected (screenshot pixel coords): {mem_text[:100]!r}")
                    beep(300, 150)
                    self._terminal("stopped", "没写入：记忆里别写截图/像素坐标，请改说 0–1000 网格坐标")
                    return
                append_memory(mem_text)
                log(f"memory append: {mem_text[:100]!r}")
                beep(1175, 60)
                self._terminal("done", f"已写入操作记忆：{mem_text[:22]}")
                return
            else:
                beep(300, 100)
            return
        if is_cancel_request(text):
            if (self._task_active() or self.rec is not None or self.asr_stream is not None
                    or self.voice_interrupted
                    or self.snap.get("state") in ("paused", "stopped")):
                log("voice cancel -> cancel_task")
                self.cancel_task()
            else:
                beep(300, 120)
            return
        if is_stop_request(text):
            if self._task_active():
                beep(440, 130)
                self._pause_task("已暂停 · 点「继续」或说「继续」接着做")
            elif self.voice_interrupted:
                log("voice stop: keep the voice-interrupted task paused")
                beep(440, 130)
                self._pause_task("已暂停 · 点「继续」或说「继续」接着做")
            elif self.snap.get("state") == "paused":
                log("voice stop: already paused")
                beep(440, 100)
            else:
                log("voice stop (nothing running)")
                beep(300, 130)
                self._terminal("stopped", "现在没有在跑的任务")
            return
        if not self._task_active() and self.goal and is_continue_request(text):
            self.resume_goal()
            return
        if self.voice_interrupted:
            self.voice_interrupted = False
            prompt, new_goal = self.merge_task(text)
            beep(1175, 60)
            self.ui(state="thinking", reply="", action="按你的新指令调整上一任务…", step=0, final=None)
            self.launch(prompt, goal=new_goal)
            return
        if self._task_active():
            old_task = self.task_text
            old_goal = self.goal or old_task
            log(f"steering running task: {old_task[:80]!r} -> {text!r}")
            self.stop_current("steer")
            time.sleep(0.4)  # let the old app session disconnect before the new one
            prev_acts = "、".join(self.task_actions[-5:])[:200]
            steered = (
                "用户在你执行上一个任务时插话了。\n"
                f"上一个任务：{old_goal}\n"
                f"刚才已执行过：{prev_acts or '（无）'}\n"
                f"用户的更新要求：{text}\n"
                "请只看当前屏幕（可能已经完成了一部分或做了一半），按更新后的要求继续或修正；不要重复已完成的操作。"
            )
            beep(1175, 60)
            beep(1175, 60)
            self.ui(state="thinking", reply="", action="按你的新要求重新规划…", step=0, final=None)
            self.launch(steered, goal=f"{old_goal}；更新：{text}")
        else:
            beep(1175, 60)
            self.ui(state="thinking", reply="", action="", step=0, final=None)
            prompt, new_goal = self.followup_task(text)
            self.launch(prompt, goal=new_goal)

    def followup_task(self, text: str) -> tuple[str, str]:
        """Short-term context: if the previous run is recent (CONTEXT_TTL),
        pass its goal + what it did into the new prompt so a correction or
        follow-up is handled together with the previous attempt."""
        lr = self.last_run
        if not lr or time.monotonic() - lr.get("t", 0.0) > CONTEXT_TTL:
            return text, text
        prev_goal = (lr.get("goal") or self.goal or "").strip()
        if not prev_goal:
            return text, text
        acts = "、".join(lr.get("actions") or [])[:300]
        reply = (lr.get("reply") or "")[:200]
        if RE_CORRECTION.search(text):
            prompt = (
                "用户的这句是在纠正/补充上一轮操作：请把上一轮的任务要求、它做过什么、结果一起考虑，按纠正后的要求调整。\n"
                f"上一次任务：{prev_goal}\n"
                f"上一次执行过：{acts or '（无）'}\n"
                f"上一次的结果/说法：{reply or '（无）'}\n"
                f"用户这次的纠正/补充：{text}\n"
                "请先看当前屏幕现在实际是什么状态，再按纠正后的要求去做；不要重复已经做对的步骤。"
            )
            return prompt, f"{prev_goal}；用户纠正：{text}"
        prompt = (
            "（上下文参考；若本次是无关的新任务就忽略这一段）"
            f"上一次任务：{prev_goal}；上一次做了：{acts or '（无）'}；结果：{reply or '（无）'}。\n"
            f"用户本次说：{text}"
        )
        return prompt, text

    def merge_task(self, text: str) -> tuple[str, str]:
        """Voice interrupted a running task: accept the new instruction on top
        of the previous task's goal / actions / result (correction if it reads
        like one, otherwise an update/补充)."""
        lr = self.last_run or {}
        prev_goal = (lr.get("goal") or self.goal or "").strip()
        if not prev_goal:
            return text, text
        acts = "、".join(lr.get("actions") or [])[:300]
        reply = (lr.get("reply") or "")[:200]
        is_corr = bool(RE_CORRECTION.search(text))
        kind = "纠正" if is_corr else "补充或更新"
        prompt = (
            "你在执行上一个任务时被用户按住说话打断了（已暂停）：下面是上一轮的情况和用户的新指令。\n"
            f"上一个任务：{prev_goal}\n"
            f"刚才已执行过：{acts or '（无）'}\n"
            f"上一次的结果/说法：{reply or '（无）'}\n"
            f"用户的新指令（{kind}）：{text}\n"
            "请先看当前屏幕现在的实际状态，再把上一个任务的要求与这条新指令一起考虑："
            "如果它是在纠正做法，就按新做法把上一任务做完（做对的部分不要重复）；如果无关，就当新任务做。"
        )
        return prompt, f"{prev_goal}；用户{kind}：{text}"

    def resume_goal(self) -> None:
        """Continue the remembered goal after a stop (voice 「继续」 or the HUD button)."""
        if not self.goal or self._task_active():
            return
        self.voice_interrupted = False
        log(f"resume: {self.goal[:80]}")
        beep(1175, 60)
        self.ui(state="thinking", reply="", action="继续之前的任务", step=0, final=None)
        self.launch(
            f"用户让你继续之前的任务：{self.goal}\n"
            "请先看当前屏幕已经做到哪一步，接着完成；不要重复已完成的操作。",
            goal=self.goal,
        )

    def _pause_task(self, reply: str) -> None:
        """Pause (not cancel): stop the live child, keep the goal, show 已暂停
        with 继续/取消 buttons and stay visible until the user resumes or cancels."""
        self.voice_interrupted = False
        if self._task_active():
            self.stop_current("pause")
        if not self.goal:
            self._terminal("stopped", reply)
            return
        now = time.monotonic()
        t0 = self.snap.get("t0") or now
        prev_reply = (self.snap.get("reply") or "")[:200]
        self.last_run = {"goal": self.goal, "actions": list(self.task_actions[-6:]),
                         "reply": prev_reply, "t": now, "state": "paused"}
        log("paused: " + reply)
        self.ui(state="paused", final=max(0.0, now - t0), action="", step=0, reply=reply)
        self.hide_at = 0.0

    def on_ui_action(self, action: str) -> None:
        """Capsule buttons: toggle = 停止/继续, cancel = 取消本次语音任务."""
        if action == "toggle":
            if self._task_active():
                self._pause_task("已暂停 · 点「继续」或说「继续」接着做")
            elif self.goal and self.snap.get("state") in ("paused", "stopped"):
                self.resume_goal()
            else:
                beep(300, 100)
        elif action == "cancel":
            self.cancel_task()

    def on_double_tap(self) -> None:
        """Double-click the push-to-talk key: cancel any running/paused task
        and close the capsule window."""
        if self.capsule is not None and getattr(self.capsule, "settings_open", lambda: False)():
            return
        log("double-click ctrl: cancel & close capsule")
        self.short_tap_deadline = 0.0
        self.cancel_task()

    def cancel_task(self) -> None:
        """Cancel this voice task: stop any live child, drop recording/ASR,
        clear the remembered goal and hide the capsule."""
        log("capsule cancel")
        self.voice_interrupted = False
        self.short_tap_deadline = 0.0
        if self._task_active():
            self.stop_current("capsule cancel")
        self.task_proc = None
        self.task_stopped = False
        self.task_gen += 1  # ignore pending live lines / taskdone of the cancelled task
        self.drop_asr += self.asr_pending
        self.asr_pending = 0
        if self.rec is not None:
            try:
                self.rec.stop()
            except Exception:
                pass
            self.rec = None
            self.held = False
            self.armed = False
        self.abort_stream()
        self.release_pcm = None
        self.release_deadline = 0.0
        self.stream_had_final = False
        self.goal = ""
        self.hide_at = 0.0
        self.ui_hide()
        beep(440, 100)

    def stop_current(self, reason: str) -> bool:
        proc = self.task_proc
        if proc is None or proc.poll() is not None:
            self.task_proc = None
            return False
        self.task_stopped = True
        log(f"stopping task ({reason})")
        if self.task_backend == "client":
            brain_control({"op": "stop"})
            try:
                proc.wait(timeout=2.5)
            except subprocess.TimeoutExpired:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        else:
            # Live CLI child: stop at once (no graceful wait), then release
            # any modifier / mouse button it may have held down.
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            release_inputs()
        return True

    def launch(self, text: str, goal: str | None = None) -> None:
        history_block = self._task_history_block()
        prompt_text = (text + "\n\n" + history_block) if history_block else text
        try:
            proc, backend, label = spawn_task(compose_task(prompt_text))
        except ValueError as exc:
            log(str(exc))
            beep(300, 200)
            self._terminal("error", str(exc)[:100])
            return
        except Exception as exc:
            log(f"client error: {type(exc).__name__}: {exc}")
            beep(300, 200)
            self._terminal("error", "启动任务失败")
            return
        self.task_gen += 1
        gen = self.task_gen
        self.task_text = text
        self.task_actions = []
        if goal is not None:
            self.goal = goal
        self.task_t0 = time.monotonic()
        self.task_backend = backend
        self.task_label = label
        self.task_stopped = False
        self.task_proc = proc
        log(f"launch[{label}]: {text[:80]!r}")
        self.ui(state="thinking", final=None)
        threading.Thread(target=self._wait_task, args=(gen, proc), daemon=True).start()

    def _wait_task(self, gen: int, proc: subprocess.Popen) -> None:
        chunks: list[str] = []
        rc = -1
        try:
            if proc.stdout is not None:
                for line in proc.stdout:
                    chunks.append(line)
                    if gen == self.task_gen:
                        self.events.put(("live", gen, line.rstrip("\r\n")))
            rc = proc.wait(timeout=30)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        self.events.put(("taskdone", gen, rc, "".join(chunks)))

    def on_task_done(self, gen: int, rc: int, out: str) -> None:
        if gen != self.task_gen:
            return
        self.task_proc = None
        stopped = self.task_stopped
        self.task_stopped = False
        tail = " | ".join(out.strip().splitlines()[-3:])[:700]
        log(f"result: rc={rc} {tail}")
        now = time.monotonic()
        st = self.snap.get("state")
        if st not in ("done", "error", "paused"):
            st = "stopped" if (stopped or rc != 0) else "done"
        t0 = self.snap.get("t0") or now
        self.ui(state=st, final=max(0.0, now - t0), action="", progress="", step=0)
        self.hide_at = 0.0 if st == "paused" else now + 4.5
        if st != "paused" or not self.last_run:
            self.last_run = {
                "goal": self.goal or self.task_text,
                "actions": list(self.task_actions[-6:]),
                "reply": (self.snap.get("reply") or "")[:200],
                "t": now,
                "state": st,
            }
        else:
            self.last_run["t"] = now
            self.last_run["state"] = "paused"
        if st != "paused":
            self._record_task_history(st)
        if not stopped:
            summary = spoken_summary(out)
            if summary:
                threading.Thread(target=speak, args=(summary,), daemon=True).start()

    def on_takeover(self, kind: str, ts: float = 0.0, is_move: bool = False) -> None:
        """Real user input during a whole-screen live task: pause, don't kill.
        A click/scroll or a clear pointer movement (>=400 px within 0.8 s)
        pauses the live task; tiny jitter is ignored, and pointer drift in
        the first 1.5 s after a launch does not pause it."""
        if self.capsule is not None and getattr(self.capsule, "settings_open", lambda: False)():
            return  # 设置面板里的键盘/鼠标操作不是在接管桌面
        if self.rec is not None or self.asr_pending:
            return  # the user is talking to us (or we are transcribing it)
        if ts and time.monotonic() - ts > 0.8:
            return  # stale (arrived before the last utterance was handled)
        if is_move and self.task_t0 and time.monotonic() - self.task_t0 < 1.5:
            return  # grace period right after launch
        if self.task_backend == "live" and self._task_active():
            log(f"user takeover ({kind}) -> pausing live task")
            self._pause_task("已让出鼠标 · 点「继续」或说「继续」接着做")

    def on_live_line(self, line: str) -> None:
        """Turn one line of the CLI/client output into capsule updates."""
        s = _TS.sub("", line).strip()
        if not s:
            return
        m = re.match(r"cmd \d+\.\d+\s+(.*)$", s)
        if m:
            cmd = m.group(1).strip()
            if cmd.startswith("say "):
                txt = _unquote(cmd[4:])
                if txt:
                    if _PROGRESS_SAY.match(txt):
                        self.ai_progress_t = time.monotonic()
                        self.task_actions = (self.task_actions + [txt])[-12:]
                        self.ui(state="running", reply=txt, progress=txt)
                    else:
                        self.ui(reply=txt)
            elif cmd.startswith("done "):
                txt = _unquote(cmd[5:])
                self.ai_progress_t = 0.0
                if txt:
                    self.ui(reply=txt, progress="")
                else:
                    self.ui(progress="")
            else:
                act = humanize_cmd(cmd)
                self.task_actions = (self.task_actions + [act])[-12:]
                upd: dict = {"state": "running", "action": act,
                             "step": int(self.snap.get("step") or 0) + 1}
                # A model-authored "正在…" line describes the intent better than
                # the raw command; let it lead for a few seconds.
                if time.monotonic() - self.ai_progress_t > 5.0:
                    upd["progress"] = act if act.startswith("正在") else "正在" + act
                self.ui(**upd)
            return
        if s.startswith("say:"):
            txt = s[4:].strip().strip('"').strip()
            if txt:
                if _PROGRESS_SAY.match(txt):
                    self.ai_progress_t = time.monotonic()
                    self.ui(state="running", reply=txt, progress=txt)
                else:
                    self.ui(reply=txt)
            return
        if s.startswith("turn ") and ":" in s:
            self.ui(state="thinking")
            return
        if s.startswith("needs_replan"):
            self.ui(state="thinking", action="屏幕变了，重新规划…")
            return
        if s.startswith("result:"):
            rest = s[7:].strip()
            summary = rest.split(":", 1)[1].strip() if ":" in rest else ""
            kw: dict = {"state": "done" if rest.startswith("done") else "stopped"}
            if summary:
                kw["reply"] = summary
            self.ui(**kw)
            return
        if s.startswith("error:"):
            self.ui(state="error", reply=s[6:].strip()[:160])
            return
        if s.startswith("c_") and " ok=" in s:
            step = int(self.snap.get("step") or 0) + 1
            if "ok=true" in s:
                self.ui(state="running", step=step)
            else:
                detail = s.split("ok=false", 1)[1].strip()
                self.ui(state="error", step=step, reply=(detail or "动作失败")[:160])
            return
        if s.startswith("posted:"):
            self.ui(state="running")
            return
        if s.startswith("[confirm]"):
            self.ui(action="等待确认…")
            return

    # ---- main worker loop
    def worker(self) -> None:
        while True:
            try:
                ev = self.events.get(timeout=0.05)
            except queue.Empty:
                ev = None
            if ev is not None:
                kind = ev[0]
                if kind == "key":
                    self.on_key(ev[1])
                elif kind == "asr":
                    self.on_asr(ev[1], ev[2])
                elif kind == "live":
                    if ev[1] == self.task_gen:
                        self.on_live_line(ev[2])
                elif kind == "taskdone":
                    self.on_task_done(ev[1], ev[2], ev[3])
                elif kind == "takeover":
                    self.on_takeover(ev[1], ev[2] if len(ev) > 2 else 0.0, ev[3] if len(ev) > 3 else False)
                elif kind == "doubletap":
                    self.on_double_tap()
                elif kind == "ui_action":
                    self.on_ui_action(ev[1])
                elif kind == "asr_partial":
                    if ev[1] == self.stream_sid and ev[2]:
                        self.ui(heard=ev[2])
                elif kind == "asr_final":
                    if ev[1] == self.stream_sid:
                        self.on_stream_final(ev[2] or "")
                elif kind == "asr_error":
                    if ev[1] == self.stream_sid:
                        log(f"ASR stream error: {ev[2]}")
                        self.asr_stream = None
                elif kind == "asr_closed":
                    if ev[1] == self.stream_sid:
                        self.asr_stream = None
                        if self.release_pcm is not None:
                            self.fallback_batch()
            self.tick_recording()
            if self.short_tap_deadline and time.monotonic() >= self.short_tap_deadline:
                self.short_tap_deadline = 0.0
                beep(300, 120)
                self._terminal("stopped", "太短了，没听清")
            if self.release_pcm is not None and time.monotonic() > self.release_deadline:
                self.fallback_batch()
            if (self.task_proc is not None and self.task_backend == "live" and self._task_active()
                    and time.monotonic() - self.task_t0 > MAX_LIVE_SECONDS):
                log("live task watchdog -> pausing")
                self._pause_task("超过 3 分钟，已暂停")
            if (self.hide_at and time.monotonic() >= self.hide_at and self.rec is None
                    and not self._task_active()
                    and self.snap.get("state") in ("done", "stopped", "error")):
                self.hide_at = 0.0
                self.ui_hide()
            self._stuck_guard()

    def _stuck_guard(self) -> None:
        """Self-heal: with no task/recording running, a tracked key that stays
        logically down for abnormally long (humans don't hold a mouse button
        for 8 s or a modifier for 30 s) is released and logged."""
        now = time.monotonic()
        if now - self._last_guard < 0.2:
            return
        self._last_guard = now
        if self._task_active() or self.rec is not None or self.asr_pending:
            self._stuck_since.clear()
            return
        down = set(_keys_down())
        for vk in list(self._stuck_since):
            if vk not in down:
                del self._stuck_since[vk]
        for vk in down:
            since = self._stuck_since.setdefault(vk, now)
            limit = 15.0 if vk in MOUSE_BUTTON_VKS else 30.0
            if now - since < limit:
                continue
            log(f"stuck-guard: 0x{vk:02X} held down {now - since:.0f}s with no task running -> releasing")
            try:
                u = ctypes.WinDLL("user32")
                if vk == 0x01:
                    u.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
                elif vk == 0x02:
                    u.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)
                elif vk == 0x04:
                    u.mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)
                else:
                    u.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)
            except Exception:
                pass
            self._stuck_since.pop(vk, None)


# --------------------------------------------------------------------------- global hooks

def install_hook(events: "queue.Queue[tuple]"):
    """Global keyboard hook: push-to-talk key, double-tap the same key to
    cancel any task and close the capsule, plus 'user takeover' for any
    other real key press while a whole-screen live task is acting."""
    key_down = False
    down_t = 0.0
    last_tap_up = 0.0
    suppress_up = False
    TAP_MAX = 0.35      # a push shorter than this counts as a tap
    DOUBLE_GAP = 0.45   # max gap between two taps to form a double-click

    def proc(nCode, wParam, lParam):
        nonlocal key_down, down_t, last_tap_up, suppress_up
        if nCode == 0:
            kb = ctypes.cast(lParam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
            ours = int(kb.dwExtraInfo) == OUR_TAG
            injected = bool(kb.flags & LLKHF_INJECTED) and not ALLOW_INJECTED
            if kb.vkCode == HOTKEY_VK and not injected and not ours:
                now = time.monotonic()
                if wParam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                    if not key_down:
                        key_down = True
                        down_t = now
                        if last_tap_up and now - last_tap_up <= DOUBLE_GAP:
                            # Second quick tap -> double-click: cancel + hide.
                            last_tap_up = 0.0
                            suppress_up = True
                            events.put(("doubletap", now))
                        else:
                            last_tap_up = 0.0
                            suppress_up = False
                            events.put(("key", "down"))
                elif wParam in (WM_KEYUP, WM_SYSKEYUP):
                    if key_down:
                        key_down = False
                        if suppress_up:
                            suppress_up = False
                        else:
                            events.put(("key", "up"))
                            hold = now - down_t
                            last_tap_up = now if hold <= TAP_MAX else 0.0
            elif wParam in (WM_KEYDOWN, WM_SYSKEYDOWN) and not injected and not ours:
                events.put(("takeover", "keyboard", time.monotonic(), False))
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    cb = HOOKPROC(proc)
    hook = user32.SetWindowsHookExW(WH_KEYBOARD_LL, cb, kernel32.GetModuleHandleW(None), 0)
    if not hook:
        raise ctypes.WinError(ctypes.get_last_error())
    return hook, cb


def install_mouse_hook(events: "queue.Queue[tuple]"):
    """Global mouse hook: a click/scroll or a clear pointer movement
    (>=400 px within 0.8 s) pauses the live task; tiny jitter is ignored."""
    st = {"last": 0.0, "x": None, "y": None, "acc": 0.0, "acc_t": 0.0}

    def proc(nCode, wParam, lParam):
        if nCode == 0:
            info = ctypes.cast(lParam, ctypes.POINTER(MSLLHOOKSTRUCT)).contents
            ours = int(info.dwExtraInfo) == OUR_TAG
            injected = bool(info.flags & LLMHF_INJECTED) and not ALLOW_INJECTED
            if not ours and not injected:
                if _in_capsule(int(info.pt.x), int(info.pt.y)):
                    return user32.CallNextHookEx(None, nCode, wParam, lParam)  # HUD clicks are UI, not takeover
                now = time.monotonic()
                if wParam == 0x0200:  # WM_MOUSEMOVE
                    x, y = int(info.pt.x), int(info.pt.y)
                    if st["x"] is not None:
                        if now - st["acc_t"] > 0.8:
                            st["acc"] = 0.0
                        st["acc"] += abs(x - st["x"]) + abs(y - st["y"])
                    st["x"], st["y"] = x, y
                    st["acc_t"] = now
                    if st["acc"] >= 400.0 and now - st["last"] >= 0.2:
                        st["last"] = now
                        st["acc"] = 0.0
                        events.put(("takeover", "mouse_move", now, True))
                else:  # button down / wheel / X buttons
                    if now - st["last"] >= 0.2:
                        st["last"] = now
                        events.put(("takeover", "mouse_click", now, False))
        return user32.CallNextHookEx(None, nCode, wParam, lParam)

    cb = HOOKPROC(proc)
    hook = user32.SetWindowsHookExW(WH_MOUSE_LL, cb, kernel32.GetModuleHandleW(None), 0)
    if not hook:
        raise ctypes.WinError(ctypes.get_last_error())
    return hook, cb


def housekeeping() -> None:
    """Keep our own logs small: drop run logs older than 14 days and rotate
    the trigger log above 5 MB. (Voice tasks have no chat context that grows;
    this is just file hygiene.)"""
    try:
        runs = RUNS_DIR / "runs"
        if runs.is_dir():
            cutoff = time.time() - 14 * 86400
            for f in runs.glob("*.jsonl"):
                try:
                    if f.stat().st_mtime < cutoff:
                        f.unlink()
                except OSError:
                    pass
    except Exception:
        pass
    try:
        if LOG.exists() and LOG.stat().st_size > 5 * 1024 * 1024:
            old = LOG.with_suffix(".log.1")
            if old.exists():
                old.unlink()
            LOG.rename(old)
    except Exception:
        pass


def acquire_mutex():
    handle = kernel32.CreateMutexW(None, False, "Local\\FreefallVoicePTT")
    if not handle or ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def selftest() -> int:
    """Offline checks for the dangerous parts. Injects no real input."""
    # 1) Win32 flag constants (documented values)
    assert MOUSEEVENTF_LEFTDOWN == 0x0002 and MOUSEEVENTF_RIGHTDOWN == 0x0008 and MOUSEEVENTF_MIDDLEDOWN == 0x0020
    assert MOUSEEVENTF_LEFTUP == 0x0004 and MOUSEEVENTF_RIGHTUP == 0x0010 and MOUSEEVENTF_MIDDLEUP == 0x0040
    assert KEYEVENTF_KEYUP == 0x0002
    down_flags = {MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_MIDDLEDOWN}
    assert not (set(MOUSE_UP_FLAGS) & down_flags), "MOUSE_UP_FLAGS must not contain a DOWN flag"

    # 2) What release_inputs() actually sends (capture with a fake user32)
    sent_mouse: list[int] = []
    sent_keys: list[tuple[int, int]] = []

    class FakeUser32:
        def keybd_event(self, vk, scan, flags, extra):
            sent_keys.append((vk, flags))

        def mouse_event(self, flags, dx, dy, data, extra):
            sent_mouse.append(flags)

        def GetAsyncKeyState(self, vk):
            return 0

    real_windll = ctypes.WinDLL
    ctypes.WinDLL = lambda name, *a, **k: FakeUser32() if name == "user32" else real_windll(name, *a, **k)
    try:
        still = release_inputs()
    finally:
        ctypes.WinDLL = real_windll
    assert sent_mouse == list(MOUSE_UP_FLAGS), f"release_inputs sent mouse flags {sent_mouse}"
    assert sent_keys and all(flags == KEYEVENTF_KEYUP for _, flags in sent_keys), sent_keys
    assert still == []

    # 3) Phrase routing
    assert is_stop_request("停") and is_stop_request("停止吧") and is_stop_request("Stop!") and is_stop_request("取消")
    assert not is_stop_request("停车场") and not is_stop_request("打开记事本")
    assert is_continue_request("继续") and is_continue_request("接着做吧") and not is_continue_request("继续打开记事本")
    assert is_cancel_request("取消") and is_cancel_request("取消吧") and is_cancel_request("算了")
    assert not is_cancel_request("停止") and not is_cancel_request("打开记事本")

    # memory_command: prefixes + natural phrases -> rule text
    assert memory_command("记住规则：打开浏览器默认用Edge") == "打开浏览器默认用Edge"
    assert memory_command("把打开浏览器默认用Edge加入底层记忆") == "打开浏览器默认用Edge"
    assert memory_command("把「打开浏览器默认用Edge」加入底层设定") == "打开浏览器默认用Edge"
    assert memory_command("以后我说打开浏览器就默认用Edge，写进底层记忆") == "以后我说打开浏览器就默认用Edge"
    assert memory_command("以后我说打开浏览器就默认用Edge写进底层设定") == "以后我说打开浏览器就默认用Edge"
    assert memory_command("请你固化这个底层记忆，以后我教你打开哔哩哔哩，你就这么打开") == "以后我教你打开哔哩哔哩，你就这么打开"
    assert memory_command("现在才是最大化窗口，请你记住这个页面，以后别犯错。这个写进底层记忆。") == "现在才是最大化窗口，以后别犯错"
    assert memory_command("请把明天下午组会加到操作记忆") == "明天下午组会"
    assert memory_command("记住：默认用 Edge 打开浏览器") == "默认用 Edge 打开浏览器"
    assert memory_command("打开记事本") is None
    assert memory_command("把窗口最大化") is None
    assert memory_command("打开记忆app") is None
    assert memory_command("这才是对的，请你记住这个底层记忆。") == "这才是对的"

    # direct bypass for DeepSeek (system proxy 127.0.0.1:7897 drops TLS)
    _e = {"NO_PROXY": "localhost,example.com", "no_proxy": "localhost"}
    ensure_direct_env(_e)
    assert _e["NO_PROXY"] == "localhost,example.com,api.deepseek.com"
    assert _e["no_proxy"] == "localhost,api.deepseek.com"
    _e2 = {}
    ensure_direct_env(_e2)
    assert _e2["NO_PROXY"] == "api.deepseek.com" and _e2["no_proxy"] == "api.deepseek.com"

    # memory pixel-coordinate guard: reject screenshot/pixel coords, allow grid
    assert has_pixel_coords("点任务栏 Edge（1280×720 截图里约在 x=45, y=707）")
    assert has_pixel_coords("截图像素坐标 (43, 707)")
    assert has_pixel_coords("按截图里 x=45，y=707 点")
    assert not has_pixel_coords("点任务栏 Edge 图标，0–1000 网格坐标 x=30, y=982")
    assert not has_pixel_coords("打开截图后等 3 秒再点击")
    assert not has_pixel_coords("记住：以后直接点任务栏 Edge 图标")

    # 4) Live progress phrases + spoken-summary filter
    assert humanize_cmd('open "Edge"') == "打开 Edge", humanize_cmd('open "Edge"')
    assert humanize_cmd("click 500 70") == "点击 500,70", humanize_cmd("click 500 70")
    assert humanize_cmd('type "打开收藏夹"') == "输入「打开收藏夹」", humanize_cmd('type "打开收藏夹"')
    assert humanize_cmd("press ctrl+l") == "按 ctrl+l", humanize_cmd("press ctrl+l")
    sample_out = ('say: "正在打开 Edge"\ncmd 1.2  say "正在打开 Edge"\n'
                  'say: "已经把 Edge 打开了"\n')
    assert spoken_summary(sample_out) == "已经把 Edge 打开了", spoken_summary(sample_out)
    assert spoken_summary('say: "正在定位收藏夹"\n') == ""

    # 5) Settings panel: voice terms parsing
    assert parse_voice_terms("张三，李四、王五\n 赵六、张三 ") == ["张三", "李四", "王五", "赵六"]
    assert parse_voice_terms("Visual Studio Code\n谷歌") == ["Visual Studio Code", "谷歌"]
    assert parse_voice_terms("Node.js、3.5 毫米。下一句") == ["Node.js", "3.5 毫米", "下一句"]
    # UIA element list hint present (v9)
    assert "UIA 元素" in LIVE_PROGRESS_HINT and "Elements" in LIVE_PROGRESS_HINT
    assert "剪贴板输数据" in LIVE_PROGRESS_HINT and "clipboard" in LIVE_PROGRESS_HINT
    print("selftest passed: mouse flags", [hex(f) for f in sent_mouse], "| key-up events", len(sent_keys))
    return 0


def main() -> int:
    global PRIVATE_FOREGROUND, FIXED_APP, NO_ACT, ALLOW_INJECTED
    ap = argparse.ArgumentParser(description="Freefall push-to-talk (hold Right Ctrl)")
    ap.add_argument("--once", metavar="WAV", help="transcribe this WAV and run it once")
    ap.add_argument("--app", help="always use this app in Private mode (e.g. notepad)")
    ap.add_argument("--private-foreground", action="store_true",
                    help="act only on the app in front when you release (default: whole screen)")
    ap.add_argument("--fullscreen", action="store_true", help="(default) act on the whole screen")
    ap.add_argument("--no-act", action="store_true", help="transcribe only, do not run Freefall")
    ap.add_argument("--allow-injected", action="store_true", help="accept injected test key events")
    ap.add_argument("--release", action="store_true", help="release mouse buttons/modifier keys now and verify")
    ap.add_argument("--selftest", action="store_true", help="offline self-test of release flags and phrase routing")
    args = ap.parse_args()
    PRIVATE_FOREGROUND = PRIVATE_FOREGROUND or args.private_foreground
    FIXED_APP = args.app
    NO_ACT = args.no_act
    ALLOW_INJECTED = args.allow_injected

    if args.selftest:
        return selftest()
    if args.release:
        still = release_inputs()
        if sys.stdout:
            print("keys still down:", [hex(v) for v in still] or "none")
        return 0 if not still else 1

    if args.once:
        wav_bytes = pathlib.Path(args.once).read_bytes()
        text = transcribe(wav_bytes)
        log(f"once heard: {text}")
        if sys.stdout:
            print("TRANSCRIPT:", text, flush=True)
        if NO_ACT or not text:
            return 0
        out = act_on_sync(text)
        if sys.stdout:
            print(out, flush=True)
        summary = spoken_summary(out)
        if summary:
            speak(summary)
        return 0

    if acquire_mutex() is None:
        log("another voice trigger is already running")
        return 1
    ensure_direct_env(os.environ)
    housekeeping()

    daemon = VoiceDaemon()
    daemon.capsule = Capsule()
    daemon.capsule.on_action = lambda action: daemon.events.put(("ui_action", action))
    daemon.capsule.load_terms = load_voice_terms
    daemon.capsule.save_terms = save_voice_terms
    daemon.capsule.save_rules = remember_rules
    daemon.capsule.rule_count = count_memory_rules
    daemon.capsule.load_rules = list_memory_rules
    daemon.capsule.edit_term = update_voice_term
    daemon.capsule.delete_term = delete_voice_term
    daemon.capsule.edit_rule = update_memory_rule
    daemon.capsule.delete_rule = delete_memory_rule
    daemon.capsule.load_voice_model = load_voice_model
    daemon.capsule.save_voice_model = save_voice_model
    daemon.capsule.load_task_model = load_task_model
    daemon.capsule.save_task_model = save_task_model
    # Pre-open the capture device so the first press also starts in ~0.1 s
    # (it does not capture until waveInStart).
    engine = Recorder()
    if engine.open():
        daemon.engine = engine
    threading.Thread(target=daemon.worker, daemon=True).start()
    hook, _cb = install_hook(daemon.events)
    mhook, _mcb = install_mouse_hook(daemon.events)
    mode = (
        f"private app={FIXED_APP}" if FIXED_APP
        else "private foreground" if PRIVATE_FOREGROUND
        else "global whole-screen"
    )
    log(f"voice trigger ready: hold {HOTKEY_NAME} to talk, release to run, hold again to steer/stop (mode={mode})")

    msg = wt.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    user32.UnhookWindowsHookEx(hook)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

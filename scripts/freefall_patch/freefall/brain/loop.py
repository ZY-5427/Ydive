"""The planner loop.

Per turn: take the newest frame, build context, stream the model, parse each
complete line and push it onto a dispatch queue while the model keeps
writing. A single dispatcher task runs safety -> executor in order. After the
stream ends, wait for the screen to react, then start the next turn with the
newest frame, held modifiers and confirmed commands.
"""

from __future__ import annotations

import asyncio
import re
import sys
import time
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from typing import Callable, TextIO, Protocol

from ..console import pad, truncate
from ..act.events import HeldState, OSEvent
from ..act.executor import ExecResult, type_refusal
from ..act.focus import FrontApp, bring_to_front
from ..act.mapping import Mapping
from ..clock import ActionTiming, SessionClock
from .. import draw
from ..commands import (
    GUIDE_VERBS,
    MAX_LABEL_CHARS,
    MAX_STROKE_POINTS,
    MAX_STROKES_PER_TURN,
    MUTATING,
    NORM1000,
    Command,
    LineParser,
    Rejected,
    coordinate_space,
    element_name,
    element_describe,
    parse_line,
    quote,
)
from ..decide import base as dq
from ..decide.base import Decider
from ..open_links import SCHEME
from ..providers.base import Message, Provider, ProviderError, blip_delay, next_step, unreadable_reply
from ..redact import error_text
from ..safety.gate import (
    AX_FOCUS_FAILED,
    CHORD_MODIFIERS,
    FOCUS_KEYS,
    MODIFIER_KEYS,
    SafetyGate,
    Verdict,
    leaves_field_at,
)
from ..safety.acting import acting
from ..safety.killswitch import KillSwitch
from ..tasks import TaskStore
from ..telemetry import Telemetry
from ..types import Frame
from ..platforms import resolve_platform
from .prompt import build_context, system_prompt
from .stream_guard import StreamGuard

DEICTIC = re.compile(r"\b(this|that|these|those|here|there|it)\b", re.I)
# Local patch (v12): roles a pixel click/double is never snapped onto: text is
# read-only, sliders/spinners/headers are position-sensitive.
_NO_SNAP_ROLES = {"text", "slider", "spinner", "header", "scrollbar"}
# How long a run or batch that ends on an error, a cancel or a closed
# connection waits for the move back and release that let go of the mouse.
LET_GO_TIMEOUT_S = 3.0
# The CLI input monitor's interrupt for a key the user pressed. While a
# terminal confirmation is open it is the user's answer, not a takeover.
# The Return (or keypad Enter) that closed the prompt can reach the monitor's
# callback a little late: for ANSWER_GRACE_S after the prompt closes only
# those keys are still the answer; any other key is a takeover.
ANSWER_KEY = "user key_down"
ANSWER_GRACE_S = 0.1
RETURN_KEYCODES = frozenset({0x0D}) if sys.platform == "win32" else frozenset({36, 76})
# The sink saw a stop after its last await before posting the line: the
# line was never sent (server/dispatch.py WireSink.execute).
STOPPED_BEFORE_SEND = "stopped_before_send"
# A keyboard line after a terminal confirmation whose target app could not be
# brought back to the front (issue #236): refused, nothing typed.
TARGET_NOT_IN_FRONT = "target app is not in front; nothing was typed"
# After an approved click while a refocus is due: how long to wait for the
# app it brings forward to read back as frontmost (_retarget).
RETARGET_WAIT_S = 0.5
# Apps a pending click is never typed into, without asking (lower case):
# password, authorization and Touch ID sheets, Gatekeeper and other system
# dialogs, notification alerts. CoreServicesUIAgent's real id is
# com.apple.coreservices.uiagent; both spellings are listed.
ADOPT_NEVER = frozenset(
    {
        "com.apple.securityagent",
        "com.apple.coreservicesuiagent",
        "com.apple.coreservices.uiagent",
        "com.apple.usernotificationcenter",
        "com.apple.localauthentication.uiagent",
    }
)
RETARGET_POLL_S = 0.05

# v18 speed: prompt size caps for the accessibility element list (the full
# table stays available to LineParser and the executor; only the prompt is
# trimmed so a huge window does not slow every turn's prefill).
MAX_PROMPT_ELEMENTS = 80
MAX_PROMPT_ELEMENT_CHARS = 4800
# Roles that keep keyboard focus once clicked or pressed (Return there
# submits the field's form or does nothing; it presses no button).
# "field" and "combobox": the roles the Rust clients (Windows, Linux) report.
TEXT_ROLES = {"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox", "field", "combobox"}


def moves_focus(cmd: Command) -> bool:
    """A line after which keyboard focus may be somewhere else: the client's
    last focus report no longer counts until a newer one arrives."""
    v, a = cmd.verb, cmd.args
    if v in ("el_focus", "el_type", "el_press", "el_double", "click", "double", "drag", "open", "close", "maximize", "restore", "fullscreen", "type"):
        return True
    if v in ("hold", "release"):
        # Any key but a lone modifier: arrows, Escape, letters with a held
        # Cmd (a shortcut may open a window) all may move focus.
        return a.get("key") == "all" or a.get("key") not in MODIFIER_KEYS
    # Every press but plain modifiers: arrows move through a list or a
    # dialog's buttons, Escape closes a sheet, Cmd+N opens a window.
    return v == "press" and not set(a["keys"]) <= MODIFIER_KEYS


def keeps_app(
    cmd: Command, hit: dict | None, focus: dict | None, held: frozenset[str], clicks_keep_app: bool = False
) -> bool:
    """A planned line after which keys surely still go to the same app:
    typing text, a move or scroll onto a known element of this turn's table
    (`hit`: the element under its point), a click or `#N` line on a text
    input when clicks cannot move the keys (`clicks_keep_app`), or a plain
    key (no Cmd, Control or Option) while the planned focus (`focus`) is a
    text input. Anything else may send keys elsewhere: open, a click on a
    button or link or on no known element, a shortcut, a held key or button,
    and a move or scroll over no known element. In Background mode the Mac
    client sends keys to the app last pointed at (`Executor.targetPID`), so a
    scroll over Slack makes that Slack even while Notes stays in front. In
    Drive with Screen capture a click is system-wide: on a part of the text
    area another window covers, it lands on that window and brings it
    forward, and keys follow the app in front."""
    v, a = cmd.verb, cmd.args
    if held & CHORD_MODIFIERS:
        return False
    if v in ("move", "scroll"):
        return "x" not in a or isinstance(hit, dict)
    if v in ("wait", "say", "note", "point", "inspect", "type"):
        return True
    if v in ("click", "double", "el_focus", "el_type", "el_press", "el_double", "close", "maximize", "restore", "fullscreen"):
        el = a.get("element") if v.startswith("el_") else hit
        return clicks_keep_app and isinstance(el, dict) and el.get("role") in TEXT_ROLES
    if v == "press":
        return not set(a["keys"]) & CHORD_MODIFIERS and isinstance(focus, dict) and focus.get("role") in TEXT_ROLES
    return False


def sends_keys(cmd: Command) -> bool:
    """A line whose input goes to the app with keyboard focus: type, press
    (key combos included), `type #N`, `press #N` and holding a key. A release
    is left out: letting go must always work."""
    if cmd.verb in ("type", "press", "el_type", "el_press"):
        return True
    return cmd.verb == "hold" and cmd.args.get("key") != "mouse"


@dataclass
class BrainConfig:
    max_turns: int = 6
    max_seconds: float = 120.0
    max_tokens: int = 600
    frames_per_turn: int = 1
    app_response_timeout_s: float = 0.6
    dry_run: bool = True
    verify_done: bool = True
    done_threshold: float = 0.5  # step_done below this: keep going, or report unverified
    # After a turn that acted but did not say done, ask step_done about the
    # whole task while the next planner turn starts; at or above this the task
    # ends verified and that turn's commands never run. None disables it.
    early_done_threshold: float | None = 0.8
    replan_check: bool | None = None  # default: on in live mode only
    replan_min_area: float = 0.02  # changes smaller than this share of the frame never trigger needs_replan
    show_events: bool = True
    # How the planner writes X Y: "auto" (the provider's convention), "pixels"
    # or "norm1000" (a 0-1000 grid, converted to the frame's pixels).
    coordinate_space: str = "auto"
    # The user's spoken language (ISO 639-1, "" = not set): a hint in the
    # planner prompt. Command words stay English whatever it is.
    language: str = ""
    # Guide mode: the teaching prompt, and every line outside GUIDE_VERBS is
    # refused here before the safety gate or the client sees it. A turn that
    # does not ask to inspect ends the run: the user acts next.
    guide: bool = False
    # The client's OS from session.create: macos, windows or linux. The
    # planner prompt names ctrl shortcuts instead of cmd off macOS.
    platform: str | None = None  # None: the brain's own OS (platforms.py)
    # The client draws every shape, the answer card and ink (capability
    # `draw`). Off: only point and the four v1 ink lines go out; other draw
    # lines are refused here with feedback.
    draw: bool = True
    # The model sees its own drawings in the screenshots (the client lets
    # the drawing layer into capture). The prompt says which marks are its own.
    draw_visible: bool = False
    # The Freefall app client runs the lines: it can `open "Name"` (prompt.py).
    app_client: bool = False
    # Background mode: input goes to one app's pid, so global shortcuts
    # (Spotlight, Start, the app switcher) never reach the system. They are
    # refused here with feedback, and the rest of that turn is skipped: its
    # typing would land in the target app instead.
    background: bool = False
    # The longest a run waits while the client holds screen frames (it
    # cannot hide a password field, or Accessibility is off) before it stops
    # and names the cause.
    frames_held_max_s: float = 30.0
    # Drive in Private mode (one shared app): keys go to that app's pid, so
    # system shortcuts and screenshot chords would do nothing or, posted to
    # the system, reach another app or copy the whole screen. Refused here
    # like Background's, with the rest of that turn.
    private_drive: bool = False


# macOS chords loginwindow handles even when posted to one app's process
# (verified: control+cmd+q sent to a single pid locks the screen): lock,
# log out, Force Quit, sleep, restart and shut down. Never sent in Background
# or Private Drive; the client refuses them in every acting mode too.
SESSION_COMBOS_MACOS = [
    {"control", "cmd", "q"},
    {"cmd", "shift", "q"},
    {"cmd", "option", "shift", "q"},
    {"cmd", "option", "escape"},
    {"cmd", "option", "shift", "escape"},
]

# Also handled by the system on macOS: the Dock, VoiceOver and the keyboard
# focus keys (menu bar, Dock, status menus).
SYSTEM_COMBOS_MACOS = [
    {"cmd", "option", "d"},
    {"cmd", "f5"},
    {"cmd", "option", "f5"},
    {"control", "f2"},
    {"control", "f3"},
    {"control", "f8"},
]

# Shortcuts the system handles, not the app in front, per platform. Key names
# are the parsed ones: win and super are `cmd`, alt is `option`, ctrl is
# `control`. control+space is left out on purpose: in an editor it is the
# app's own completion shortcut.
GLOBAL_COMBOS = {
    "macos": [
        {"cmd", "space"},
        {"cmd", "option", "space"},
        {"cmd", "tab"},
        {"cmd", "shift", "tab"},
        *SESSION_COMBOS_MACOS,
        *SYSTEM_COMBOS_MACOS,
    ],
    "windows": [
        {"cmd"},
        {"cmd", "s"},
        {"cmd", "r"},
        {"cmd", "tab"},
        {"control", "escape"},
        {"option", "tab"},
        {"option", "shift", "tab"},
    ],
    "linux": [
        {"cmd"},
        {"cmd", "space"},
        {"cmd", "tab"},
        {"option", "tab"},
        {"option", "shift", "tab"},
        {"option", "f2"},
    ],
}


# macOS screenshot chords: cmd+shift+3/4/5 save or (with control) copy
# the whole screen or a part of it, outside the shared app.
SCREENSHOT_COMBOS = [{"cmd", "shift", k} | c for k in ("3", "4", "5") for c in (set(), {"control"})]


def chord_keys(keys: list[str]) -> set[str]:
    """The keys of a chord as compared: right-hand modifiers as left, fn and
    globe dropped (only control, cmd, option, shift and the main key count)."""
    out = {k.removeprefix("right") if k.startswith("right") and k != "right" else k for k in keys}
    return out - {"fn", "globe"}


def private_drive_shortcut(cmd: Command, platform: str | None = None) -> bool:
    """True for a `press` Private Drive refuses: a system-wide shortcut, or
    on macOS a screenshot chord."""
    if global_shortcut(cmd, platform):
        return True
    if cmd.verb != "press" or resolve_platform(platform) != "macos":
        return False
    keys = chord_keys(cmd.args["keys"])
    return keys in SCREENSHOT_COMBOS


def global_shortcut(cmd: Command, platform: str | None = None) -> bool:
    """True for a `press` of a system-wide shortcut on this platform, such as
    cmd+space on macOS or win or alt+tab on Windows."""
    if cmd.verb != "press":
        return False
    keys = chord_keys(cmd.args["keys"])
    return keys in GLOBAL_COMBOS[resolve_platform(platform)]


def same_app(opened: str, front: str) -> bool:
    """Is `front` (the frontmost app's name) what `open "opened"` asked for?
    Loose: "Chrome" matches "Google Chrome"; a folder opens in Finder."""
    a = opened.strip().lower().removesuffix(".app").strip()
    b = front.strip().lower().removesuffix(".app").strip()
    return bool(a and b) and (a in b or b in a or b == "finder")


@dataclass
class RunResult:
    status: str  # done | asked | unverified | max_turns | timeout | stopped | stuck | error
    summary: str = ""
    turns: int = 0
    commands: int = 0
    timings: list[ActionTiming] = field(default_factory=list)
    error: str | None = None
    verified_p: float | None = None  # step_done probability when the model said done
    # status "error": the provider's name ("openai:gpt-6-luna") when the model
    # call itself failed (bad key, rate limit, network, a reply that could not
    # be read); "" for any other failure.
    failed_model: str = ""


class Printer:
    def __init__(self, clock: SessionClock, out: TextIO | None = None):
        self.clock = clock
        self.out = out or sys.stdout

    def __call__(self, msg: str) -> None:
        self.out.write(f"[{self.clock.now():7.3f}] {msg}\n")
        self.out.flush()

    def raw(self, msg: str) -> None:
        self.out.write(msg + "\n")
        self.out.flush()


def _mono_to_session(clock: SessionClock, mono: float | None) -> float | None:
    return None if mono is None else clock.from_mono(mono)


class FrameSource(Protocol):
    def latest(self, n: int = 1) -> list[Frame]: ...
    def newest(self) -> Frame | None: ...
    async def wait_first(self, timeout: float = 5) -> Frame | None: ...
    async def wait_change_after(self, t: float, timeout: float, client_t: float | None = None) -> Frame | None: ...
    async def wait_for(self, predicate, timeout: float, poll: float | None = None) -> Frame | None: ...


class CommandSink(Protocol):
    held: HeldState
    killswitch: KillSwitch

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult: ...
    def release_all(self) -> list[OSEvent]: ...




def user_says_refresh(brain) -> bool:
    """True only when the user's current instruction explicitly asks to refresh/reload."""
    raw = str(getattr(brain, "task", "") or "")
    part = raw.rsplit("【用户指令】", 1)[-1] if "【用户指令】" in raw else raw
    part = re.split(r"【(?:极速|自然回应)", part)[0]
    return bool(re.search(r"刷新|重新加载|reload|refresh", part, re.I))



def _scan_browser_windows_for_text(needle: str) -> bool:
    """Best-effort read-only UIA text search across visible browser windows (Edge/Chrome).
    Used by `waitfor` so opening a URL in a background browser tab still detects page text."""
    if sys.platform != "win32" or not needle:
        return False
    try:
        import ctypes
        from ctypes import wintypes
        u32 = ctypes.windll.user32
        hwnds: list[int] = []
        CMP = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def cb(h, _lp):
            if u32.IsWindowVisible(h) and u32.GetWindowTextLengthW(h) > 0:
                cls = ctypes.create_unicode_buffer(64)
                u32.GetClassNameW(h, cls, 64)
                if cls.value in ("Chrome_WidgetWin_1",):
                    hwnds.append(int(h))
            return True

        u32.EnumWindows(CMP(cb), 0)
        if not hwnds:
            return False
        from .uia_win import _uia_setup, _ours
        auto, U = _uia_setup()
        nl = needle.lower()
        with auto.UIAutomationInitializerInThread():
            for h in hwnds[:3]:
                if _ours(h):
                    continue
                try:
                    root_c = auto.ControlFromHandle(h)
                    if root_c is None:
                        continue
                    # Search text and tab/control elements for matching name (top 300 nodes)
                    found, visited = _uia_tree_has_text(root_c, nl, max_nodes=260)
                    if found:
                        return True
                except Exception:
                    continue
    except Exception:
        pass
    return False


def _uia_tree_has_text(root_ctrl, nl: str, max_nodes: int = 260) -> tuple[bool, int]:
    stack = [root_ctrl]
    cnt = 0
    while stack and cnt < max_nodes:
        e = stack.pop()
        cnt += 1
        try:
            nm = (e.Name or "")
            if nm and nl in nm.lower():
                return True, cnt
        except Exception:
            pass
        try:
            kids = e.GetChildren()
            if kids:
                # cap direct fan-out to keep scan <300ms
                for k in kids[:40]:
                    stack.append(k)
        except Exception:
            pass
    return False, cnt




def _read_office_selection_info() -> str:
    """Read-only Office selection summary (never selects/deselects/closes anything)."""
    try:
        import subprocess as _sp, json as _js, os as _os
        ps = (
            "$app = $null; "
            "foreach ($p in @('PowerPoint.Application','Word.Application','Excel.Application')) { "
            "  try { $app = [Runtime.InteropServices.Marshal]::GetActiveObject($p); if ($app) { break } } catch {} }; "
            "if (-not $app) { exit 0 }; "
            "try { "
            "  if ($null -ne $app.ActivePresentation) { $s = $app.ActiveWindow.Selection; $n = 0; try { $n = [int]$s.ShapeRange.Count } catch {}; "
            "    Write-Output (\"PowerPoint shapes selected = \" + $n + \"; slide index = \" + $app.ActiveWindow.View.Slide.SlideIndex + \"\") } "
            "  elseif ($null -ne $app.ActiveWorkbook) { $r = $app.Selection.Address(); Write-Output (\"Excel selected range = \" + $r) } "
            "  elseif ($null -ne $app.ActiveDocument) { $t = $app.Selection.Text; Write-Output (\"Word selected text length = \" + $t.Length) } "
            "} catch {}"
        )
        r = _sp.run(["powershell", "-NoProfile", "-STA", "-WindowStyle", "Hidden", "-Command", ps],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=0.35,
                    creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0x08000000))
        out = (r.stdout or "").strip()
        if not out:
            return ""
        if "selected = 0" in out:
            return out + " — NO shapes are currently selected! To select/move/align shapes use `office select_ppt ...` or `office` commands (do NOT double-click or use blind Alt menus)."
        return out + " — shapes ARE selected. Preserve this selection: do NOT click elsewhere or press blind ribbon shortcuts; use `office` commands which keep selection intact."
    except Exception:
        return ""


def _norm_simple(s: str) -> str:
    import re as _re
    return _re.sub(r"[\s\u200b\u200e\u200f]+", "", (s or "").lower())


def _title_similar_simple(a: str, b: str) -> float:
    na, nb = _norm_simple(a), _norm_simple(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if na in nb or nb in na:
        return 0.85
    ga = {na[i:i + 2] for i in range(max(1, len(na) - 1))}
    gb = {nb[i:i + 2] for i in range(max(1, len(nb) - 1))}
    return (2.0 * len(ga & gb) / (len(ga) + len(gb))) if ga and gb else 0.0


def is_blank_new_tab_title_local(t: str) -> bool:
    import re as _re
    t = (t or "").strip()
    if not t:
        return True
    if _re.fullmatch(r"(新建标签页|新标签页|无标题|new\s*tab|about:blank)", t, _re.I):
        return True
    return False


class Brain:

    # A mutating line, or a line a `point` returns, that is denied, declined
    # or fails stops the run (public #296): the lines after it were planned
    # on it having run, and a failed `open` would leave queued typing aimed
    # at the previous app. The server's brain stops or recovers on each line
    # in its own _dispatch.
    stops_on_refused_line = False  # voice batch: a failed/refused line skips the rest of its batch, never kills the whole run

    def __init__(
        self,
        *,
        provider: Provider,
        decider: Decider | None,
        ring: FrameSource,
        executor: CommandSink,
        gate: SafetyGate,
        clock: SessionClock,
        telemetry: Telemetry | None = None,
        tasks: TaskStore | None = None,
        killswitch: KillSwitch | None = None,
        config: BrainConfig | None = None,
        printer: Printer | Callable[[str], None] | None = None,
        cursor: Callable[[], tuple[float, float]] | None = None,
        ax_chain: Callable[[float, float], list] | None = None,
        user_idle: Callable[[], float] | None = None,
        pointer=None,
        elements=None,
        app_notes=None,
        front_app: FrontApp | None = None,
        frames_held: Callable[[], tuple[str, float] | None] | None = None,
        frame_ready: Callable[[Frame], bool] | None = None,
    ):
        self.provider = provider
        # (reason, brain time the hold was reported) while the client holds
        # screen frames, else None (server/session.py). No turn plans on, and
        # no done is judged from, a frame that arrived before the hold.
        self.frames_held = frames_held
        self._verify_held: str | None = None  # why the last done check was not judged
        self.frame_ready = frame_ready
        # Reads and activates the frontmost app (act/focus.py); the CLI sets
        # it in live mode. None: keyboard lines are never refocused.
        self.front_app = front_app
        # Issue #236. When a terminal confirmation opens, the app in front
        # (the target) is recorded; when it closes, the app the user answered
        # in. An approved click after it records the app it brought forward
        # (`_retarget`). Until a keyboard line has been refocused,
        # `_refocus_due` is set.
        self._refocus_due = False
        self._refocus_target: int | None = None
        self._answered_in: int | None = None
        # The target this line was refocused to; re-read right before the send.
        self._send_to: int | None = None
        # An approved click left the app the user answered in (the terminal)
        # in front for the whole retarget wait: the app it brings, if any,
        # is not known yet. The next keyboard line adopts an app that is
        # neither the old target nor the terminal, else it is refused.
        self._target_pending = False
        # The user's per-app notes (app_notes.AppNotes); None = none sent.
        self.app_notes = app_notes
        # Pointer lane for `point "..."` lines; None = not available here.
        self.pointer = pointer
        # Accessibility element tables from the client (elements.ElementStore);
        # None = no tables here, coordinates only.
        self.elements = elements
        self.table = None  # the table shown to the model this turn
        # Where the pointer and keyboard focus will be once the lines assessed
        # so far have run (safety gate targets, `_plan`), and where the
        # held mouse button went down.
        self._pointer_at: tuple[int, int] | None = None
        self._focus: dict | None = None  # planned keyboard focus, None = unknown
        self._client_stale = False  # a line planned this turn moves focus: the client's report is old
        self._stale_target = False  # an element line hit stale_target: skip this reply, replan next turn
        self._shell_calls = 0  # local patch (v15): guarded shell lines run this task (capped)
        self._planned_held: set[str] = set()  # keys held once the planned lines have run
        # Bundle id of the app in front when the turn began, until a planned
        # line may bring another forward (`_plan`); None = unknown.
        self._plan_app: str | None = None
        self._hold_points: dict[int, tuple[int, int] | None] = {}  # id(hold mouse line) -> where it presses
        self._held_at: tuple[int, int] | None = None  # where the held mouse button went down
        self._focus_moved_t = 0.0  # monotonic time the last focus-moving line ran
        self._releasing = False  # letting go of a held mouse button as a run ends: the stop checks let it through
        self._moving_back = False  # the let-go move back is out and has not finished
        self.decider = decider
        self.ring = ring
        self.space = coordinate_space(provider, (config or BrainConfig()).coordinate_space)
        self.executor = executor
        self.gate = gate
        self.clock = clock
        self.telemetry = telemetry
        self.tasks = tasks or TaskStore()
        self.note_task_id: int | None = None  # the CLI shares its database with other processes
        self.killswitch = killswitch or executor.killswitch
        self.cfg = config or BrainConfig()
        self.print = printer or Printer(clock)
        self.cursor = cursor
        self.ax_chain = ax_chain
        self.user_idle = user_idle
        self.confirmed: list[str] = []
        self.feedback: list[str] = []
        self.transcript: list[str] = []
        self.hints: list[str] = []
        # Hints that go to the model but stay out of run logs (the user's memory).
        self.private_hints: list[str] = []
        self.timings: list[ActionTiming] = []
        self.extra_images: list[Frame] = []
        self._exec_abort_batch: str | None = None  # same-turn failure barrier (like dsh-preset-cua plan-guard)
        self.interrupted = asyncio.Event()
        # A terminal confirmation is open, and when the last one opened and
        # closed (time.monotonic): see ANSWER_KEY and _answers_prompt.
        self._answering = False
        self._asked_t = float("inf")
        self._answered_t = float("-inf")
        # User takeovers that were not ignored: the CLI stops a type line
        # when this changes while it types (Executor.user_event_count).
        self.takeovers = 0
        self.task_from_partial = False
        self._done_summary: str | None = None
        self._last_dispatch_t: float | None = None
        self._last_dispatch_client_t: float | None = None  # the client's own clock (ack `at`)
        self._last_posted_client_t: float | None = None  # same, for _last_mutating_cmd only
        self._last_mutating_cmd: Command | None = None
        self._changes_at_mutation: int | None = None  # the ring's change count before that command
        self._seq_at_mutation: int | None = None  # the ring's newest frame seq before that command
        self._watchers: list[asyncio.Task] = []  # app-response clocks, outlive their turn
        self._hold: asyncio.Event | None = None  # set = the next turn's commands may run
        self._turn_mutated = False
        self._model_failed = False  # the last turn ended because the model call failed
        self._turn_commands = 0  # command lines of the current turn handed to the dispatcher
        self._blip_sleep = asyncio.sleep  # the wait before planning a turn again after a model blip; tests replace it
        self.last_point = None  # PointResult of the last `point` line
        self._inspected = False  # guide: this turn asked to inspect, so another turn follows
        self._showed = False  # guide: this turn had a line that was not refused
        self._refused_turn = False  # background: a global shortcut was refused, skip the rest of the turn
        # Mouse drawing this turn (commands.MAX_STROKES_PER_TURN, MAX_STROKE_POINTS):
        # strokes started, move points in the stroke held now, and whether a
        # line went past a limit (the rest of the turn is skipped).
        self._turn_strokes = 0
        self._stroke_points = 0
        self._stroke_capped = False
        self._opened: str | None = None  # name of the last `open "..."` that ran
        self.said: list[str] = []  # say lines, in order (guide answers, follow-up context)
        # Verbs this turn ran (refused and denied lines included): a turn of
        # only say (and note/task) lines is a question to the user.
        self._turn_verbs: set[str] = set()
        self.draw_budget = draw.DrawBudget()
        # Repeated-step guard: the action lines of this turn and of the last
        # turn that acted, and how many turns in a row repeated them.
        self._turn_actions: list[str] = []
        self._prev_actions: list[str] = []
        self._repeat_streak = 0
        self.replans_skipped = 0  # stale-plan checks the element table answered without a frame upload
        # Areas (changed_rect) that changed on their own during this task, not
        # right after an action: a video, a ticker, an animated ad.
        self._changing_areas: list[list[int]] = []
        self._repeat_blocked: list[str] = []  # display lines for the stuck result
        # v18 B9: same click / element press again while nothing changed ->
        # feed back instead of clicking the same dead spot forever.
        self._last_ineff_cmd: str | None = None
        self._last_ineff_sig: str | None = None
        self._last_ineff_changes: int | None = None
        self._last_ineff_msg: str | None = None
        # Click crosshair + self-check tracking: remember where each click ACTUALLY landed
        # in the model's coordinate space so we can draw/print it on later screenshots and
        # attach a zoomed crop around the cursor hotspot automatically.
        self._last_click_grid: tuple[float, float] | None = None
        self._auto_zoom_streak: int = 0
        self._last_auto_zoom_cursor: tuple[float, float] | None = None
        self._last_click_menu_open: bool = False
        # Browser new-tab tracking to prevent duplicate link/video opens when target
        # opens in a background tab without changing current tab's pixels.
        self._pre_click_tabs: list[dict] | None = None
        self._pre_click_browser_hwnd: int = 0
        self._opened_target_items: list[dict] = []  # [{'title':..., 'sig':..., 't': mono}]
        self._tab_switch_done_for: str = ""  # last new-tab title we auto-switched to
        self._recent_click_pts: list[tuple[float, float, float]] = []  # (mono_t, shot_x, shot_y) of posted clicks
        self._turn_click_boxes: list[tuple[int, int]] = []  # coarse buckets clicked in current turn
        self._opened_targets: set[str] = set()  # targets already opened in THIS task (prevent repeated app/tab spawning)
        self._taskbar_clicks: dict[str, float] = {}  # coarse taskbar slot -> last click mono time

    def _click_sig(self, cmd: Command) -> str | None:
        """Stable identity for a click / element press across turns (v18 B9)."""
        a = cmd.args
        if cmd.verb in ("el_press", "el_double"):
            el = a.get("element") or {}
            if not isinstance(el, dict):
                return None
            cx = int(float(el.get("x", 0)) + float(el.get("w", 0)) / 2)
            cy = int(float(el.get("y", 0)) + float(el.get("h", 0)) / 2)
            return f"el:{el.get('role')}:{el.get('title') or el.get('name')}:{cx // 20}:{cy // 20}"
        if "x" in a and "y" in a:
            btn = str(a.get("button") or "left").lower()
            return f"pt:{btn}:{round(float(a['x']) / 24)}:{round(float(a['y']) / 24)}"
        return None

    # ------------------------------------------------------------------ utils
    def _log(self, type_: str, **fields) -> None:
        if self.telemetry:
            self.telemetry.event(type_, **fields)

    def _answers_prompt(self, keycode: int | None, at: float) -> bool:
        """Was a key pressed at `at` (time.monotonic, on the monitor's
        thread) part of the answer to a terminal confirmation? The loop may
        handle the key's callback long after it was pressed (it is busy
        posting a typed chunk), so the window is judged by when the key was
        pressed, never by when the loop got to it."""
        if at < self._asked_t:
            # Pressed before the last prompt opened, even when the loop
            # handles it only while that prompt is open: a takeover.
            return False
        if self._answering:
            return True
        # Any key pressed while the prompt was open, or a Return or keypad
        # Enter that came up to ANSWER_GRACE_S after it closed (also one that
        # reads the same time as the close on a 15.6 ms Windows clock). Any
        # other key at or after the close is a takeover.
        return at < self._answered_t or (keycode in RETURN_KEYCODES and at - self._answered_t < ANSWER_GRACE_S)

    def interrupt(self, reason: str = "user input", keycode: int | None = None, at: float | None = None) -> None:
        """Called from the input monitor (on the loop) when the user takes
        over. `at`: time.monotonic when the key was pressed (None: now)."""
        if reason == ANSWER_KEY and self._answers_prompt(keycode, time.monotonic() if at is None else at):
            # The user is typing the answer to a terminal confirmation (y,
            # Return), or its Return arrived late: not a takeover. The kill
            # switch (Esc twice) and a mouse takeover still stop the line.
            self._log("interrupt_ignored", reason=reason)
            return
        if reason.startswith("user"):
            self.takeovers += 1
            if self._target_pending:
                # Issue #236: after the user takes over, the app a pending
                # click may bring is never adopted, and the old target is not
                # typed into either: no target until the next prompt records
                # one, so a keyboard line before it is refused (log only).
                self._target_pending = False
                self._refocus_target = None
                self._log("refocus", line="", result="pending_cleared", reason=reason)
        self.interrupted.set()
        self._log("interrupt", reason=reason)

    def add_utterance(self, text: str) -> None:
        """Final transcript. If the task started from a partial, upgrade it."""
        self.transcript.append(text)
        if self.task_from_partial and getattr(self, "task", None):
            self.task_from_partial = False
            if text.strip() != self.task.strip():
                self.feedback.append(f"The user finished speaking; full request: {text!r}")
                self.task = text

    def _cursor_px(self, frame: Frame) -> tuple[int, int] | None:
        if not self.cursor or frame.display is None:
            return None
        try:
            gx, gy = self.cursor()
        except Exception:
            return None
        return Mapping.for_frame(frame).to_shot(gx, gy)

    def _frame_with_cursor_badge(self, frame: Frame, cursor_px) -> Frame:
        """Draw a bright cyan crosshair ring at the current cursor position on the
        screenshot copy sent to the model (never mutates the capture ring)."""
        if cursor_px is None:
            return frame
        try:
            import io
            from PIL import Image, ImageDraw
            cx, cy = int(cursor_px[0]), int(cursor_px[1])
            im = Image.open(io.BytesIO(frame.jpeg)).convert("RGB")
            draw = ImageDraw.Draw(im)
            r = 13
            # Draw crosshair centered EXACTLY on cursor hotspot (tip of arrow)
            draw.ellipse((cx - r - 2, cy - r - 2, cx + r + 2, cy + r + 2), outline=(0, 0, 0), width=3)
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(0, 230, 255), width=3)
            # Solid center dot marks the exact pixel the cursor tip points at
            draw.ellipse((cx - 3, cy - 3, cx + 3, cy + 3), fill=(0, 230, 255), outline=(0, 0, 0))
            draw.line((cx - r - 8, cy, cx - r // 2, cy), fill=(0, 230, 255), width=3)
            draw.line((cx + r // 2, cy, cx + r + 8, cy), fill=(0, 230, 255), width=3)
            draw.line((cx, cy - r - 8, cx, cy - r // 2), fill=(0, 230, 255), width=3)
            draw.line((cx, cy + r // 2, cx, cy + r + 8), fill=(0, 230, 255), width=3)
            # If the mouse later moved elsewhere (e.g. to a button), also mark the last
            # click landing spot with a small orange dot + label so the model can see
            # where that click actually hit.
            if self._last_click_grid is not None:
                lx, ly = self._last_click_grid
                if self.space == NORM1000:
                    px = lx * frame.width / 1000.0
                    py = ly * frame.height / 1000.0
                else:
                    px, py = lx, ly
                if abs(px - cx) > 20 or abs(py - cy) > 20:
                    draw.ellipse((px - 5, py - 5, px + 5, py + 5), fill=(255, 140, 0), outline=(0, 0, 0))
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=85)
            return Frame(buf.getvalue(), frame.width, frame.height, frame.t, frame.seq,
                         frame.display, frame.changed, frame.diff, frame.label, dict(frame.meta))
        except Exception:
            return frame

    async def _decide(self, questions, *, text: str, images=()) -> list | None:
        if self.decider is None:
            return None
        t0 = time.perf_counter()
        try:
            # asyncio.timeout, not wait_for: on Python 3.11 wait_for drops a
            # cancel that lands as the answer arrives (tests/test_no_wait_for.py).
            async with asyncio.timeout(8.0):
                answers = await self.decider.decide(questions, text=text, images=list(images))
        except Exception as exc:
            self.print(f"decide {','.join(q.name for q in questions)} failed: {type(exc).__name__}: {str(exc)[:120]}")
            self._log("decision_error", questions=[q.name for q in questions], error=str(exc)[:300])
            return None
        ms = (time.perf_counter() - t0) * 1000
        self._log(
            "decision",
            backend=getattr(self.decider, "name", ""),
            ms=round(ms, 1),
            answers=[{k: v for k, v in a.__dict__.items() if v is not None} for a in answers],
        )
        return answers

    # --------------------------------------------------------------- grounding
    async def ground_target(self, utterance: str, frame: Frame) -> None:
        """Resolve 'this/that' to an AX element near the cursor via `target`."""
        if not DEICTIC.search(utterance) or not self.ax_chain or not self.cursor or frame.display is None:
            return
        try:
            gx, gy = self.cursor()
            chain = self.ax_chain(gx, gy)
        except Exception:
            return
        labels, seen = [], set()
        for el in chain:
            lbl = el.label()
            if lbl not in seen:
                seen.add(lbl)
                labels.append((lbl, el))
        if len(labels) < 2:
            if labels:
                self.hints.append(f"Element under the cursor: {labels[0][0]}")
            return
        answers = await self._decide(
            [dq.target([l for l, _ in labels])], text=f"User said: {utterance}", images=[frame]
        )
        if not answers or answers[0].choice is None:
            return
        el = dict(labels)[answers[0].choice]
        m = Mapping.for_frame(frame)
        center = m.to_shot(el.x + el.w / 2, el.y + el.h / 2) if el.w else None
        if center and self.space == NORM1000:
            center = (round(center[0] * 1000 / frame.width), round(center[1] * 1000 / frame.height))
        where = f" at {center[0]} {center[1]}" if center else ""
        self.hints.append(f"User most likely means: {answers[0].choice}{where}")
        self.print(f"target -> {answers[0].choice}{where}")

    # ---------------------------------------------------------------- dispatch
    def refuses(self, cmd: Command) -> bool:
        """Guide mode never acts: True for every line it does not allow.
        Background mode: True for global shortcuts and the rest of their turn,
        but never for the move back and release that let go of the mouse.
        After a refusal skips the rest of a turn, a release line still runs:
        letting go of what is held always does (as `_stroke_limit`), so a
        `hold shift` before the refused line is not left down."""
        if self._refused_turn and not self.cfg.guide and self._lets_go(cmd):
            return False
        if (
            self.cfg.background
            and not self._releasing
            and (self._refused_turn or global_shortcut(cmd, self.cfg.platform))
        ):
            return True
        if (
            self.cfg.private_drive
            and not self._releasing
            and (self._refused_turn or private_drive_shortcut(cmd, self.cfg.platform))
        ):
            return True
        if not self.cfg.guide and not self._releasing and (self._refused_turn or self._type_too_long(cmd)):
            return True  # a type line too long for this backend, and the rest of its turn
        return self.cfg.guide and cmd.verb not in GUIDE_VERBS

    def _lets_go(self, cmd: Command) -> bool:
        """A release that lets go of something: any key, or the mouse while it is held."""
        if cmd.verb != "release":
            return False
        return cmd.args.get("key") != "mouse" or self._held_at is not None or self.gate.mouse_held()

    def _type_too_long(self, cmd: Command) -> str | None:
        """The refusal for a `type` line longer than the backend types in one
        line (Windows: `max_type_chars`, public #1260), else None. Refused here,
        not by the executor, so the run goes on and the model splits the text."""
        limit = getattr(getattr(self.executor, "backend", None), "max_type_chars", None)
        if cmd.verb != "type" or limit is None:
            return None
        return type_refusal(len(cmd.args.get("text", "")), limit)

    def _not_run(self, cmd: Command) -> None:
        """A line that did not run (refused, skipped, denied or failed) was
        planned at stream time as if it would: drop the focus it planned."""
        if moves_focus(cmd):
            self._focus = None

    def _refuse(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> None:
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        if not self.cfg.guide:
            # Background: never a `done` from a turn whose plan could not run.
            if self._refused_turn:
                self.confirmed.append(f"{cmd.as_written} (skipped: an earlier line was refused)")
            else:
                self._refused_turn = True
                if (why := self._type_too_long(cmd)) is not None:
                    n = len(cmd.args.get("text", ""))
                    self.confirmed.append(f"type ({n} characters) (refused: too long for one type line)")
                    self.feedback.append(f"{why} The rest of that turn was skipped.")
                    self.print(f"  REFUSED type of {n} characters: too long for one type line")
                    self._log("type_too_long", chars=n)
                    self._finish_timing(timing)
                    return
                if self.cfg.private_drive:
                    self.confirmed.append(f"{cmd.as_written} (refused: private mode)")
                    if resolve_platform(self.cfg.platform) == "macos":
                        why = (
                            "in Private mode keys go only to the shared app, so system shortcuts (app search, "
                            "the app switcher) and screenshots do nothing"
                        )
                    else:
                        why = "in Private mode system shortcuts and screenshots are not sent"
                    self.feedback.append(
                        f"{cmd.as_written} refused: {why}. Work inside the shared app. "
                        "The rest of that turn was skipped."
                    )
                    self.print(f"  REFUSED {cmd.raw}: private mode")
                    self._log("private_refused", line=cmd.raw)
                    self._finish_timing(timing)
                    return
                self.confirmed.append(f"{cmd.as_written} (refused: background mode)")
                can_open = self.cfg.app_client and resolve_platform(self.cfg.platform) == "macos"
                how = (
                    'To launch or switch to an app write open "App Name".'
                    if can_open
                    else "Work inside the app you are given, or click inside one of its windows."
                )
                self.feedback.append(
                    f"{cmd.as_written} refused: in Background mode keys reach only the app in front, so system "
                    f"shortcuts (app search, the app switcher) do nothing. {how} The rest of that turn was skipped."
                )
                self.print(f"  REFUSED {cmd.raw}: background mode")
                self._log("background_refused", line=cmd.raw)
            self._finish_timing(timing)
            return
        self.confirmed.append(f"{cmd.as_written} (refused: guide mode never acts)")
        self.feedback.append(
            f"{cmd.as_written} refused: Guide mode never acts. Show it with point, circle or arrow "
            "and let the user do it."
        )
        self.print(f"  REFUSED {cmd.raw}: guide mode")
        self._log("guide_refused", line=cmd.raw)
        self._finish_timing(timing)

    def refuses_draw(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Check a draw line once (capability and limits). True: refused here,
        with feedback for the model; the run goes on (a drawing is not an action)."""
        if cmd.verb not in draw.ALL_DRAW_VERBS:
            return False
        timing.extra["draw_checked"] = True
        why = self._draw_refusal(cmd)
        if why is None:
            return False
        if assessment is not None:
            assessment.cancel()
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        self.confirmed.append(f"{cmd.as_written} (not drawn: {why})")
        self.feedback.append(f"{cmd.as_written} not drawn: {why}")
        self.print(f"  NOT DRAWN {cmd.raw}: {why}")
        self._log("draw_refused", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def skips_past_stroke_limit(self, cmd: Command, timing: ActionTiming, assessment: asyncio.Task | None) -> bool:
        """Count a line against this turn's mouse-drawing limits, once, in
        command order. True: it went past a limit, or an earlier line did, so
        it is skipped. A drawing is otherwise bounded only by the model's
        reply, and the prompt's limit is only text. Not a denial: the run goes
        on, and the model finishes the drawing on the next turn."""
        timing.extra["stroke_checked"] = True
        why = self._stroke_limit(cmd)
        if why is None:
            return False
        first = not self._stroke_capped
        self._stroke_capped = True
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            self._hold_points.pop(id(cmd), None)
            self._planned_held.discard("mouse")  # the button never goes down
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["soft"] = True
        timing.extra["stroke_limit"] = True
        self.confirmed.append(f"{cmd.as_written} (skipped: {why})")
        if first:
            self.feedback.append(
                f"{cmd.as_written} and the rest of that turn were skipped: {why}. One turn draws at most "
                f"{MAX_STROKES_PER_TURN} strokes and {MAX_STROKE_POINTS} move points in one stroke; "
                "look at the new screenshot and draw the rest now."
            )
            self.print(f"  SKIPPED {cmd.raw}: {why}")
            self._log("stroke_limit", line=cmd.raw, reason=why)
        self._finish_timing(timing)
        return True

    def _stroke_limit(self, cmd: Command) -> str | None:
        """Why a line may not run under this turn's drawing limits, or None.
        Counts strokes (`drag`, `hold mouse`) and moves while the button is
        held. Once a line went past, every later line of the turn is skipped,
        except a release: letting go of what is held always runs."""
        held = self._held_at is not None or self.gate.mouse_held()
        if self._stroke_capped:
            if cmd.verb == "release" and (cmd.args.get("key") != "mouse" or held):
                return None
            return "an earlier line went past the drawing limit"
        if cmd.verb == "drag" or (cmd.verb == "hold" and cmd.args.get("key") == "mouse"):
            if self._turn_strokes >= MAX_STROKES_PER_TURN:
                return f"more than {MAX_STROKES_PER_TURN} strokes in one turn"
            self._turn_strokes += 1
            if cmd.verb == "hold":
                self._stroke_points = 0
        elif cmd.verb == "move" and held:
            if self._stroke_points >= MAX_STROKE_POINTS:
                return f"more than {MAX_STROKE_POINTS} move points in one stroke"
            self._stroke_points += 1
        return None

    def _draw_refusal(self, cmd: Command) -> str | None:
        """Why a draw line may not go out (capability, limits), or None."""
        if not self.cfg.draw and not draw.is_legacy(cmd):
            return (
                "this client cannot draw that; use say, point, or plain circle, arrow and highlight "
                "lines without labels, ids or options"
            )
        return self.draw_budget.check(cmd, self.clock.now())

    def draw_event(self, kind: str, ids: list[str] | None = None, by: str = "user") -> None:
        """The client reported something about the drawings (`draw.event`)."""
        if kind == "cleared":
            self.draw_budget.cleared()
        elif kind == "dismissed":
            self.draw_budget.dismissed(ids or [])
        line = draw.feedback_line(kind, ids, by)
        # The same news twice tells the model nothing new (a drawing that
        # settled twice, a repeated pause): keep the first copy.
        if line not in self.feedback:
            self.feedback.append(line)

    def _hit(self, x: int, y: int) -> dict | None:
        """The smallest element of this turn's table under a point, or None."""
        table = self.table
        if table is None:
            return None
        hits = [
            (el["w"] * el["h"], n, el)
            for n, el in table.elements.items()
            if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
        ]
        return min(hits, key=lambda h: (h[0], h[1]))[2] if hits else None

    def _under(self, cmd: Command) -> str:
        """For a pixel click, the smallest element of this turn's table under
        the point (`button "Delete selected"`); "" when there is no table, no
        element there, or the command is not a click."""
        if cmd.verb not in ("click", "double") or "x" not in cmd.args:
            return ""
        el = self._hit(cmd.args["x"], cmd.args["y"])
        return element_describe(el) if el else ""

    def client_focus(self) -> dict | None:
        """The element with keyboard focus as the client last reported it
        (client.state `ax_focus`), as an element dict; None here."""
        return None

    def _note_focus_moved(self) -> None:
        """A line that may have moved keyboard focus just ran: older focus
        reports from the client no longer count."""
        self._focus_moved_t = time.monotonic()

    def _focused(self) -> list[dict]:
        """What Space or Return would press: the brain's planned focus and,
        unless a line planned since may have moved focus, the client's report
        when it is newer than the last line that did. Both are checked: a
        fresh report of button "Delete selected" asks even when an earlier
        turn planned focus on a text field. [] when neither can be named
        (the gate then asks)."""
        out = [self._focus] if self._focus is not None else []
        if not self._client_stale and (f := self.client_focus()):
            out.append(f)
        return out

    def _plan(self, cmd: Command) -> dict:
        """What the safety gate needs about where a line lands, as
        `gate.assess` keywords. Call once per command in command order: it
        also advances the planned pointer, keyboard focus and held keys,
        which streamed lines are assessed against before the earlier lines
        have run.

        targets:
        - click / double: the element under the point; drag: under the drop.
        - hold mouse / release mouse: the element under the pointer (the last
          point a line moved it to), since a button fires where it is
          released.
        - press or hold of Space or Return, and typing a space or line break:
          the focused element (`_focused`).
        held: keys a `hold` line before this one keeps down, so `hold cmd`
        then `press return` is checked as Cmd+Return.
        app: the bundle id of the app keys went to when the turn began
        (`_plan_app`, read by `front_bundle()`), until a line planned before
        this one may have sent keys elsewhere (`keeps_app`); then None for the
        rest of the turn."""
        v, a = cmd.verb, cmd.args
        held = frozenset(self._planned_held)
        app, focus_before = self._plan_app, self._focus
        out: list[dict | None] = []
        focus_key = (v == "press" and bool(set(a["keys"]) & FOCUS_KEYS)) or (v == "hold" and a.get("key") in FOCUS_KEYS)
        if v in ("click", "double") and "x" in a:
            out.append(self._hit(a["x"], a["y"]))
        elif v == "drag":
            out.append(self._hit(a["x2"], a["y2"]))
        elif (
            v in ("hold", "release")
            and (a.get("key") == "mouse" or (a.get("key") == "all" and "mouse" in self._planned_held))
            and self._pointer_at is not None
        ):
            out.append(self._hit(*self._pointer_at))
        elif focus_key or (v == "type" and any(c in a["text"] for c in " \n\r")):
            out += self._focused()
        targets = [e for e in out if e]
        # Planned state after this line.
        if v in ("move", "click", "double", "scroll") and "x" in a:
            self._pointer_at = (a["x"], a["y"])
        elif v == "drag":
            self._pointer_at = (a["x2"], a["y2"])
        if v == "hold" and a.get("key") == "mouse":
            self._hold_points[id(cmd)] = self._pointer_at
            self._planned_held.add("mouse")
        elif v == "hold":
            self._planned_held.add(a["key"])
        elif v == "release" and a.get("key") == "all":
            self._planned_held.clear()
        elif v == "release":
            self._planned_held.discard(a["key"])
        if moves_focus(cmd):
            self._client_stale = True
            if v in ("el_type", "type") and leaves_field_at(a["text"]) >= 0:
                # A typed Tab, backtab or Escape (any control character but a
                # line break) can move focus to a control the brain cannot
                # name: the next Space, Return or spaced text asks.
                self._focus = None
            elif v in ("el_focus", "el_type"):
                self._focus = a.get("element")
            elif v == "type":
                pass  # typing stays in the focused element
            elif v in ("el_press", "click", "double") or focus_key:
                # A text field keeps focus once clicked; a button may open a
                # dialog whose default button takes it.
                el = a.get("element") if v == "el_press" else (targets[0] if targets else None)
                self._focus = el if el and el.get("role") in TEXT_ROLES else None
            else:
                self._focus = None
        if v in ("click", "double"):
            hit = targets[0] if targets else None
        elif v in ("move", "scroll") and "x" in a:
            hit = self._hit(a["x"], a["y"])
        else:
            hit = None
        if not keeps_app(cmd, hit, focus_before, held, self.clicks_keep_app()):
            self._plan_app = None
        return {"targets": targets, "held": held, "app": app}

    async def _let_go_before_exit(self, why: str) -> None:
        """A run is ending (done, early done, max turns, timeout, an
        interrupt, an error or a cancel) with the mouse button still down.
        Letting go where the pointer is would fire the control under it: move
        back to where the button went down and let go there first, even after
        a stop. Best effort: if the move does not run, the button stays down."""
        if self._held_at is None:
            return
        frame = self.ring.newest()
        release = parse_line("release mouse")
        if frame is None or not isinstance(release, Command):
            return
        now = self.clock.now()
        timing = ActionTiming(0, 0, f"release mouse  [{why}]", frame.t, now, now, now, now)
        self._releasing = True
        try:
            await self._release_where_pressed(release, timing, frame)
        finally:
            self._releasing = False

    async def _let_go_bounded(self, why: str) -> None:
        """`_let_go_before_exit` within LET_GO_TIMEOUT_S, for a run or a
        batch that is ending on an error, a cancel or a closed connection.
        When the move back stalls (a slow client), the release still goes
        out after it: the client runs lines in order, so it lets go where the
        move left the pointer, not over the control the drag ended on."""
        try:
            async with asyncio.timeout(LET_GO_TIMEOUT_S):
                await self._let_go_before_exit(why)
        except BaseException:
            pass  # best effort; held input is released after this either way
        if self._moving_back:
            self._moving_back = False
            try:
                async with asyncio.timeout(1):
                    await self._release_after_stalled_move()
            except BaseException:
                pass

    async def _release_after_stalled_move(self) -> None:
        """Send `release mouse` without waiting for it to run. Commands run
        in this process here, so a move back cannot stall: nothing to do."""

    async def _release_where_pressed(self, release: Command, timing: ActionTiming, frame: Frame) -> None:
        """A refused `release mouse` still leaves the button down, and letting
        go where the pointer is (Stop and Esc twice release every held
        button) would fire the control under it. Move back to where the
        button went down and let go there, only once the move ran: dragging
        off a control before letting go cancels it. Both lines skip the gate:
        they undo a press the gate allowed."""
        at, self._held_at = self._held_at, None
        if at is None:
            return
        back = parse_line(f"move {at[0]} {at[1]}", width=frame.width, height=frame.height)
        if not isinstance(back, Command):
            return
        self._pointer_at = at
        for c in (back, release):
            done = asyncio.get_running_loop().create_future()
            done.set_result(Verdict("allow", "release where pressed (the release was refused)"))
            now = self.clock.now()
            t = ActionTiming(
                timing.turn, timing.index, f"{c.raw}  [release where pressed]", timing.frame_t, now, now, now, now
            )
            self._moving_back = c is back  # stays set if the move stalls and is cancelled
            await self._dispatch(c, t, frame, done)
            self._moving_back = False
            ran = (
                self.timings
                and self.timings[-1] is t
                and t.extra.get("verdict") == "allow"
                and not t.extra.get("error")
            )
            if not ran:
                # Not let go here, where the drag got to: releasing held
                # input (the executor, or the client's own stop) takes the
                # button back to where it went down first.
                self.print(f"  {c.raw} did not run: held input is let go where the button went down")
                return

    def _snap(self, cmd: Command) -> Command:
        """Snap pointer lines onto the element of this turn's table they aim at.

        - `point X Y` on an element becomes `point #N`: the client then flies
          to the element's exact frame (re-read when it runs) instead of the
          model's pixel guess. The smallest element under the point wins.
        - `click X Y` (left, once) on an enabled named control becomes
          `press #N`; `double X Y` keeps the gesture at the control's exact
          centre. Only when the point sits inside the middle 70% of the
          control: a click near an edge may target a position (slider, text
          line), and is left as written. The executor re-reads the live
          control before acting, so a control that moved is not clicked at
          its old coordinates."""
        table = self.table
        if table is None:
            return cmd
        if cmd.verb == "point_at":
            x, y = cmd.args["x"], cmd.args["y"]
            hits = [
                (el["w"] * el["h"], n, el)
                for n, el in table.elements.items()
                if el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]
            ]
            if not hits:
                return cmd
            _, n, el = min(hits, key=lambda h: (h[0], h[1]))
            label = cmd.args.get("label") or element_name(el)[:MAX_LABEL_CHARS]
            line = f"point #{n}" + (f" {quote(cmd.args['label'])}" if cmd.args.get("label") else "")
            return Command(
                "el_point",
                {"el": n, "element": el, "table": table.table, "label": label},
                line,
                cmd.index,
                source=cmd.as_written,
            )
        if cmd.verb not in ("click", "double"):
            return cmd
        a = cmd.args
        x, y = a.get("x"), a.get("y")
        if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
            return cmd
        if cmd.verb == "click" and (a.get("button", "left") != "left" or a.get("count", 1) != 1):
            return cmd
        hits = []
        for n, el in table.elements.items():
            if el.get("enabled") is False:
                continue
            if str(el.get("role") or "") in _NO_SNAP_ROLES:
                continue
            if not (el["x"] <= x < el["x"] + el["w"] and el["y"] <= y < el["y"] + el["h"]):
                continue
            cx, cy = el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0
            if abs(x - cx) > max(4.0, 0.35 * el["w"]) or abs(y - cy) > max(4.0, 0.35 * el["h"]):
                continue
            hits.append((el["w"] * el["h"], n, el, cx, cy))
        if not hits:
            return cmd
        _, n, el, cx, cy = min(hits, key=lambda h: (h[0], h[1]))
        if cmd.verb == "click":
            return Command(
                "el_press",
                {"el": n, "element": el, "table": table.table},
                f"press #{n}",
                cmd.index,
                source=cmd.as_written,
            )
        args = dict(a)
        args["x"], args["y"] = int(round(cx)), int(round(cy))
        return Command("double", args, f"double {args['x']} {args['y']}", cmd.index, source=cmd.as_written)

    def _stopping(self) -> bool:
        """The kill switch or an interrupt is set, outside the move back and
        release that let go of a held mouse button (those run after a stop)."""
        return (self.killswitch.stopped or self.interrupted.is_set()) and not self._releasing

    def _skip_stopped(self, cmd: Command, timing: ActionTiming, held: set[str] | None = None) -> None:
        """The run stopped while this line waited for the gate (the decider,
        or the user's answer): it is not sent. Not a failure or a denial, so
        an interrupt stays an interrupt and does not become a stop. `held` is
        the gate's held keys before this line's finalize."""
        timing.dispatched_t = self.clock.now()
        timing.extra["skipped"] = "interrupted"
        if held is not None and held != self.gate.held:
            # finalize counted a hold (or a release) that never reached the OS.
            self.gate.held.clear()
            self.gate.held.update(held)
        if cmd.verb in MUTATING and self._turn_actions and self._turn_actions[-1] == cmd.as_written:
            self._turn_actions.pop()  # _repeats recorded a line that never ran
        if cmd.verb in draw.ALL_DRAW_VERBS:
            self.draw_budget.release(cmd)
        if cmd.verb == "hold" and cmd.args.get("key") == "mouse":
            self._planned_held.discard("mouse")  # the button never went down
        self._not_run(cmd)
        self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
        self.print(f"  SKIPPED {cmd.raw}: stopped before it was sent")
        self._log("stop_skipped", line=cmd.raw)
        self._finish_timing(timing)

    async def _finalize(self, cmd: Command, assessed: Verdict) -> Verdict:
        """gate.finalize. In the CLI the user answers a confirmation at the
        terminal, and the input monitor sees those keys: while the prompt is
        open they are the answer, not a takeover (`interrupt`)."""
        confirm = self.gate.confirm
        if confirm is None or self.cfg.app_client:
            return await self.gate.finalize(cmd, assessed)

        async def answered(c: Command, v: Verdict) -> bool:
            return await self._ask_terminal(confirm, c, v)

        self.gate.confirm = answered
        try:
            return await self.gate.finalize(cmd, assessed)
        finally:
            self.gate.confirm = confirm

    async def _ask_terminal(self, confirm, c: Command, v: Verdict) -> bool:
        """One terminal confirmation (the gate's, or `_ask_to_adopt`'s). While
        it is open the keys the user types are the answer, not a takeover."""
        self._answering = True
        self._asked_t = time.monotonic()
        try:
            if self.front_app is not None:
                # Every prompt records the app in front again (an approved
                # click may have brought another app forward since the
                # last one), unless that is the app the user answered the
                # last prompt in: then the terminal is still in front and
                # the target recorded before stays. Not readable: no
                # target, and the next keyboard line is refused.
                front = await asyncio.to_thread(self.front_app.front_pid)
                if front is None or front != self._answered_in:
                    self._refocus_target = front
                    self._target_pending = False
            ok = await confirm(c, v)
        finally:
            self._answering = False
            self._answered_t = time.monotonic()
            if self.front_app is not None:
                self._refocus_due = True
                self._answered_in = None
        if self.front_app is not None:
            self._answered_in = await asyncio.to_thread(self.front_app.front_pid)
        return ok

    async def _ask_to_adopt(self, cmd: Command, pid: int) -> str | None:
        """A click is pending and an app that is neither the old target nor
        the terminal is in front: it may be the app the click brought, or one
        that came forward on its own (a Gatekeeper or update dialog). Ask the
        user, through the terminal prompt, before typing into it. Returns None
        on a yes (the prompt re-recorded the target and the app answered in,
        as any prompt does), else the reason the line is refused: no terminal
        prompt here, an unreadable bundle id, a system agent on the floor list
        (`ADOPT_NEVER`, refused without asking), or a no."""
        confirm = self.gate.confirm
        if confirm is None or self.cfg.app_client or self.front_app is None:
            return "adopt_cannot_ask"
        bundle = await asyncio.to_thread(self.front_app.bundle_id, pid)
        if bundle is None:
            return "adopt_bundle_unknown"
        if bundle.lower() in ADOPT_NEVER:
            self._log("refocus", line=cmd.verb, result="adopt_never", bundle=bundle)
            return "adopt_never"
        name = await asyncio.to_thread(self.front_app.app_name, pid) or bundle
        verdict = Verdict("confirm", reason=f'the click brought "{name}" ({bundle}) forward; type into it?')
        self._log("refocus", line=cmd.verb, result="adopt_ask", bundle=bundle)
        # The prompt records the app in front when it opens as the target, as
        # every prompt does. Only an explicit yes that still names this app
        # may keep it: on a no, a timeout, EOF, Ctrl+C, an exception, or a
        # yes after the app in front changed (`adopt_changed`), the target
        # is dropped. A refusal can become "skipped: interrupted" (mouse input
        # while answering) and the run goes on: the next keyboard line before
        # a new prompt must then be refused (`no_target`), never sent to it.
        adopted = False
        try:
            if not await self._ask_terminal(confirm, cmd, verdict):
                return "adopt_declined"
            target, answered_in = self._refocus_target, self._answered_in
            if self._target_pending or target != pid or answered_in is None or target == answered_in:
                return "adopt_changed"
            adopted = True
            return None
        finally:
            if not adopted:
                self._refocus_target = None
                self._target_pending = False
                self._log("refocus", line=cmd.verb, result="adopt_target_dropped")

    async def _refocus(self, cmd: Command) -> str | None:
        """Issue #236: before the first keyboard line after a terminal
        confirmation, bring the target app back to the front and check it is
        frontmost. Returns TARGET_NOT_IN_FRONT when it cannot (the line must
        not be sent), else None. Also refused: no target (the frontmost app
        could not be read) and a target that is the app the user answered in
        (the terminal was in front when the prompt opened), since typing
        there is what this guards against; the app the user answered in
        could not be read (the terminal check cannot be made); a third app
        in front, neither the target nor the app the user answered in, when
        no click is pending (a dialog that came forward on its own), or
        unreadable. With a pending target (`_retarget`: a click left the
        terminal in front): the terminal or the old target in front is
        refused (the click brought nothing that can be confirmed), and any
        other app in front is adopted as the target only after the user says
        yes at a terminal prompt (`_ask_to_adopt`; system agents and an
        unreadable bundle id are refused without asking). On success the target is kept in `_send_to`
        for `_still_in_front`."""
        if not self._refocus_due or self.front_app is None or not sends_keys(cmd) or self._stopping():
            return None
        target, answered_in = self._refocus_target, self._answered_in
        if target is None or answered_in is None or target == answered_in:
            if target is None:
                result = "no_target"
            elif answered_in is None:
                result = "answered_in_unknown"
            else:
                result = "target_is_terminal"
            return self._refuse_keys(cmd, result)
        front = await asyncio.to_thread(self.front_app.front_pid)
        if self._target_pending:
            if front is None or front == answered_in:
                return self._refuse_keys(cmd, "pending_terminal_in_front")
            if front == target:
                return self._refuse_keys(cmd, "pending_old_target_in_front")
            why = await self._ask_to_adopt(cmd, front)
            if why is not None:
                return self._refuse_keys(cmd, why)
            if self._stopping():
                return None  # stopped during the ask: the stop check skips the line
            # A yes for this app: the ask recorded it as the target (clearing
            # pending) and the app the user answered in.
            target, answered_in = self._refocus_target, self._answered_in
            front = await asyncio.to_thread(self.front_app.front_pid)
            if front != target and front != answered_in:
                return self._refuse_keys(cmd, "other_app_in_front")
            self._log("refocus", line=cmd.verb, result="adopted")
        elif front != target and front != answered_in:
            return self._refuse_keys(cmd, "other_app_in_front")
        how = await asyncio.to_thread(bring_to_front, self.front_app, target)
        self._log("refocus", line=cmd.verb, result="ok" if how else "not_in_front", via=how)
        if not how:
            return self._refuse_keys(cmd, None)
        self._refocus_due = False
        self._send_to = target
        return None

    async def _still_in_front(self, cmd: Command) -> str | None:
        """Issue #236: right before a refocused keyboard line is sent, read
        the front app once more. Another app may have come forward during or
        after the activation (a late window from an earlier click): refused,
        TARGET_NOT_IN_FRONT. No refocus for this line: None."""
        target = self._send_to
        if target is None or self.front_app is None:
            return None
        front = await asyncio.to_thread(self.front_app.front_pid)
        if front == target:
            return None
        self._refocus_due = True
        return self._refuse_keys(cmd, "moved_before_send")

    def _refuse_keys(self, cmd: Command, result: str | None) -> str:
        if result is not None:
            self._log("refocus", line=cmd.verb, result=result)
        self.print(f"  REFUSED {cmd.verb} line: {TARGET_NOT_IN_FRONT}")
        return TARGET_NOT_IN_FRONT

    async def _retarget(self, cmd: Command) -> None:
        """Issue #236: an approved line that may bring another app forward (a
        click, `open`) ran after a prompt and before any keyboard line. Wait
        briefly for the front app to change from the one the user answered
        in, and record it as the target, so a keyboard line after the user
        goes back to the terminal is sent to that app, not to the app
        recorded at the prompt. Still the terminal when the wait ends: the
        target is pending (the app the click brings may come later; see
        `_refocus`). Not readable: no target (the keyboard line is refused). The app the
        user answered in unknown: nothing to compare with, so no retarget
        (the keyboard line is refused in `_refocus`)."""
        if not self._refocus_due or self.front_app is None or sends_keys(cmd) or not moves_focus(cmd):
            return
        if self._answered_in is None:
            return
        front = await asyncio.to_thread(self._front_after_line)
        if front is None or front != self._answered_in:
            self._refocus_target = front
            self._target_pending = False
            self._log("refocus", line=cmd.verb, result="retarget" if front is not None else "no_target")
        else:
            # A second click that leaves the terminal in front re-arms pending
            # from this click (log only).
            result = "pending_rearmed" if self._target_pending else "pending"
            self._target_pending = True
            self._log("refocus", line=cmd.verb, result=result)

    def _front_after_line(self) -> int | None:
        assert self.front_app is not None
        front = None
        for i in range(max(1, round(RETARGET_WAIT_S / RETARGET_POLL_S))):
            if i:
                time.sleep(RETARGET_POLL_S)
            front = self.front_app.front_pid()
            if front is not None and front != self._answered_in:
                return front
        return front

    async def _dispatch(
        self,
        cmd: Command,
        timing: ActionTiming,
        frame: Frame,
        assessment: asyncio.Task | None = None,
        plan: dict | None = None,
    ) -> None:
        """Gate and run one line. `plan` is the `_plan(cmd)` the caller made
        for `assessment`; a fast line checked again gets the same keywords."""
        if self._stopping():
            self._not_run(cmd)
            self.confirmed.append(f"{cmd.as_written} (skipped: interrupted)")
            if assessment is not None:
                assessment.cancel()
            return
        self._turn_verbs.add(cmd.verb)
        # Hard guard: never maximize/fullscreen unless the USER's instruction itself
        # explicitly asked for it (self.task also embeds bottom memory rules that mention
        # maximize, so strip those and look only after 【用户指令】).
        raw_t = str(getattr(self, "task", "") or "")
        user_part = raw_t.rsplit("【用户指令】", 1)[-1] if "【用户指令】" in raw_t else raw_t
        # Cut off appended progress hints before matching intent words
        user_part = re.split(r"【(?:自然回应|防重复|效率原则)", user_part)[0]
        # Last correction/update clause is the freshest intent
        m_upd = re.findall(r"(?:用户(?:本次说|的补充|纠正)[：:]|用户的新指令[^：:\n]*[：:]|更新[：:]|纠正后的要求[：:])\s*([^\n]+)", user_part)
        intent_text = m_upd[-1] if m_upd else user_part
        wants_max = bool(re.search(r"最大化|铺满|放大窗口|maximize", intent_text, re.I)) and not re.search(
            r"(?:不要|别|不用|禁止)[^，。；\n]{0,6}(?:最大化|铺满)", intent_text
        )
        wants_fs = bool(re.search(r"全屏|fullscreen|\bf11\b", intent_text, re.I)) and not re.search(
            r"(?:退出|关闭|取消)[^，。；\n]{0,4}全屏|(?:不要|别|不用|禁止)[^，。；\n]{0,6}(?:全屏)", intent_text
        )
        is_win_up = False
        if cmd.verb == "press" and sys.platform == "win32":
            kl = [k.lower() for k in (cmd.args.get("keys") or ())]
            is_win_up = kl in (["cmd", "up"], ["win", "up"])
        if (
            (cmd.verb == "maximize" and not wants_max)
            or (cmd.verb == "fullscreen" and not wants_fs)
            or (is_win_up and not wants_max)
        ):
            if assessment is not None:
                assessment.cancel()
            self._not_run(cmd)
            await self.gate.finalize(cmd, Verdict("deny", "unrequested maximize/fullscreen blocked"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "allow"
            timing.extra["unrequested_resize"] = True
            msg = (
                "Skipped maximize/fullscreen (user did not ask for it). Continue with the remaining commands (e.g. `done`) normally. Do NOT retry maximize."
                "Keep window size unchanged and continue with the original task; do NOT retry maximize/F11/win+up."
            )
            self.feedback.append(msg)
            self.confirmed.append(f"{cmd.as_written} (blocked: unrequested maximize/fullscreen)")
            self.print(f"  SKIPPED {cmd.raw}: user did not ask to maximize/fullscreen")
            self._log("unrequested_maximize_blocked", line=cmd.as_written)
            self._finish_timing(timing)
            return
        # Windows 11 safety: `win+up` cycles Snap layouts instead of pure maximize.
        # Rewrite it into native ShowWindow(SW_MAXIMIZE) so windows never snap to half-screen.
        if cmd.verb == "press" and sys.platform == "win32":
            keys_l = [k.lower() for k in (cmd.args.get("keys") or ())]
            if keys_l == ["cmd", "up"] or keys_l == ["win", "up"]:
                cmd = Command("maximize", {"text": "current"}, 'maximize "current"', cmd.index, source=cmd.as_written)
                timing.extra["rewritten_from"] = "win+up"
                # Fast-action path below handles it cleanly
                if assessment is not None:
                    assessment.cancel()
                from .native_win import maximize_window
                self._fast_action(cmd, timing, lambda: maximize_window("current", dry_run=bool(self.cfg.dry_run)))
                return
            kl_norm = [("ctrl" if k in ("ctrl", "control") else k) for k in keys_l]
            if kl_norm in (["ctrl", "r"], ["ctrl", "f5"], ["f5"]):
                # Ctrl+R / F5 refresh: allow at most ONCE per task unless user explicitly asked to refresh.
                # Prevents planner template loops ("refresh -> scroll -> inspect" every turn).
                if not user_says_refresh(self):
                    now_r = time.monotonic()
                    if getattr(self, "_refresh_used", False):
                        self._not_run(cmd)
                        if assessment is not None:
                            assessment.cancel()
                        timing.dispatched_t = self.clock.now()
                        timing.extra["verdict"] = "allow"
                        timing.extra["duplicate_refresh"] = True
                        msg = "Refresh (Ctrl+R / F5) already used once in this task — SKIPPED duplicate refresh. Do NOT refresh again; work with the current page screenshot and Elements to find the video/item and click it directly."
                        self.feedback.append(msg)
                        self.confirmed.append(f"{cmd.as_written} (skipped: already refreshed once)")
                        self.print(f"  SKIPPED {cmd.raw}: refresh already used once in this task")
                        self._log("duplicate_refresh_skipped", line=cmd.as_written)
                        self._finish_timing(timing)
                        return
                    self._refresh_used = True
            if keys_l in (["cmd", "e"], ["win", "e"]):
                # Win+E on Windows 11 opens Home (主文件夹), NOT This PC, and every
                # press spawns a NEW Explorer window. Allow at most one Win+E per task;
                # later presses focus the already-open Explorer window instead.
                now_e = time.monotonic()
                last_e = getattr(self, "_last_wine_t", 0.0)
                if last_e and now_e - last_e < 600.0:
                    if assessment is not None:
                        assessment.cancel()
                    from .native_win import focus_explorer
                    cmd = Command("window", {"text": "资源管理器"}, 'window "资源管理器"', cmd.index, source=cmd.as_written)
                    timing.extra["rewritten_from"] = "win+e"
                    self._fast_action(
                        cmd, timing,
                        lambda: focus_explorer(dry_run=bool(self.cfg.dry_run)),
                    )
                    self.feedback.append(
                        "Win+E was already pressed earlier and each press opens a NEW window; "
                        "focused the existing Explorer window instead. Do NOT press Win+E again."
                    )
                    return
                self._last_wine_t = now_e
            if keys_l == ["f11"]:
                # Block F11 spam: at most once per 20 s in this run; redirect casual "最大化" away from F11.
                now_m = time.monotonic()
                if now_m - getattr(self, "_last_f11_t", 0.0) < 20.0:
                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    await self.gate.finalize(cmd, Verdict("deny", "F11 repeat blocked"))
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "deny"
                    msg = "Blocked repeated F11 (it toggles immersive fullscreen back and forth). If the task is window maximize, run maximize 'current' instead; if exiting fullscreen, use Escape."
                    self.feedback.append(msg)
                    self.confirmed.append(f"press f11 (blocked: repeat F11)")
                    self.print("  SKIPPED press f11: repeat F11 blocked within 20s")
                    self._log("f11_blocked", line=cmd.as_written)
                    self._finish_timing(timing)
                    return
                self._last_f11_t = now_m
        if cmd.verb in ("settle", "wait", "inspect", "office", "open"):
            self._blind_menu_chain = None
        if cmd.verb == "press":
            kl_chain = [("alt" if k in ("alt", "option") else k.lower()) for k in (cmd.args.get("keys") or ())]
            if "alt" in kl_chain:
                # Pressing Alt starts ribbon KeyTips: following letters depend on which ribbon tab opened.
                # Allow the Alt combination itself ONCE, then require observation before chaining more letters.
                self._blind_menu_chain = "+".join(kl_chain)
            elif getattr(self, "_blind_menu_chain", None) and re.search(r"菜单|快捷键|alt\+", str(getattr(self, "task", "") or "")) is None:
                # Blind chain letter after alt+... without user explicitly asking for a shortcut sequence -> skip benignly
                if not (self._blind_menu_chain and self._blind_menu_chain.startswith("ctrl+") and kl_chain[0] in ("c", "v", "a", "s", "z", "x")):
                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "allow"
                    timing.extra["benign_click_skip"] = True
                    msg = (
                        f"Blind menu-key chain skipped: you pressed `{self._blind_menu_chain}` and immediately queued `{cmd.as_written}` WITHOUT looking at the screen. "
                        "Menu positions/KeyTips depend on the CURRENT active ribbon tab and selection. Pressing blind keys can also cancel multi-selection! "
                        "Look at the current screenshot / Elements NOW (issue `settle 300` or `inspect` or use native `office` commands) before the next action. Do NOT write `done` until you verify the effect."
                    )
                    self.feedback.append(msg)
                    self.confirmed.append(f"{cmd.as_written} (skipped: blind menu chain needs observation)")
                    self.print(f"  SKIPPED {cmd.raw}: observe screen after menu shortcut first")
                    self._finish_timing(timing)
                    return

        if cmd.verb == "settle":
            if assessment is not None:
                assessment.cancel()
            self._last_mutating_cmd = None  # settle already observed screen reaction locally
            await self._do_settle(int(cmd.args.get("ms") or 1500), timing)
            return
        if cmd.verb == "waitfor":
            if assessment is not None:
                assessment.cancel()
            self._last_mutating_cmd = None
            if cmd.args.get("timeout_ms"):
                timing.extra["waitfor_timeout_ms"] = int(cmd.args["timeout_ms"])
            await self._do_waitfor(str(cmd.args.get("text") or ""), timing)
            return
        # Prevent self-defeating "open dropdown menu -> immediately press Escape closing it" pattern
        # (common in PPT color palettes: model clicks 填充 to open palette, then writes press escape which closes palette!).
        if cmd.verb == "press" and sys.platform == "win32" and "escape" in [k.lower() for k in (cmd.args.get("keys") or ())]:
            now_esc = time.monotonic()
            recent_menu_act = any(kw in str(cmd_txt) for cmd_txt in self.confirmed[-4:]
                                  for kw in ("填充", "颜色", "fill", "Fill", "菜单", "in open menu", "in open popover", "样式", "边框"))
            task_asks_esc = bool(re.search(r"退出|关闭弹窗|取消|按Esc|按 esc", str(getattr(self, "task", "") or ""), re.I))
            if not task_asks_esc and getattr(self, "_color_palette_clicked_t", 0) > 0 and now_esc - getattr(self, "_color_palette_clicked_t", 0) < 8.0:
                self._not_run(cmd)
                if assessment is not None:
                    assessment.cancel()
                timing.dispatched_t = now_esc
                timing.extra["verdict"] = "allow"
                timing.extra["benign_click_skip"] = True
                msg = "ESC BLOCKED: You just opened a menu / colour palette dropdown — pressing Escape would CLOSE it before selecting! Do NOT press Escape now; look at the colour palette / submenu on screen and click the desired colour item (e.g. the RED swatch) directly."
                self.feedback.append(msg)
                self.confirmed.append(f"{cmd.as_written} (skipped: would close open palette)")
                self.print(f"  SKIPPED {cmd.raw}: palette/menu open, do not press Escape")
                self._finish_timing(timing)
                return
        if cmd.verb in ("press", "click", "el_press", "double") and sys.platform == "win32":
            # Mark timestamp when interacting with colour/menu dropdowns (color palette items)
            _c_lbl = " ".join(f.get("title", "") for f in (self.confirmed and [] or []))
            # Check via cmd args element or coordinate
            _el_t = str((cmd.args.get("element") or {}).get("title", "")) if isinstance(cmd.args.get("element"), dict) else ""
            if any(w in _el_t for w in ("填充", "颜色", "样式", "边框", "Fill", "Color")) or (cmd.verb == "el_press") and isinstance(cmd.args.get("element"), dict) and str(cmd.args.get("element", {}).get("layer", "")) in ("menu", "popover"):
                self._color_palette_clicked_t = time.monotonic()

        if self.refuses(cmd):
            self._refuse(cmd, timing, assessment)
            return
        if "draw_checked" not in timing.extra and self.refuses_draw(cmd, timing, assessment):
            return
        if "stroke_checked" not in timing.extra and self.skips_past_stroke_limit(cmd, timing, assessment):
            return
        if cmd.verb in MUTATING and self._repeats(cmd):
            self._not_run(cmd)
            if assessment is not None:
                assessment.cancel()
            # Close the client's pending check without asking or posting the action.
            await self.gate.finalize(cmd, Verdict("deny", "repeated action"))
            timing.dispatched_t = self.clock.now()
            timing.extra["verdict"] = "deny"
            timing.extra["repeat_skipped"] = True
            self._repeat_blocked.append("type [redacted]" if cmd.verb in ("type", "el_type") else cmd.as_written)
            self.confirmed.append(f"{cmd.as_written} (skipped: the same action already ran in the last two turns)")
            self.print(f"  SKIPPED {cmd.raw}: repeated")
            self._log("repeat_skipped", line=cmd.raw)
            self._finish_timing(timing)
            return
        # v18 B9: a click on the exact same spot / element again while the
        # screen has not changed since the last try is almost always a miss:
        # refuse it locally with actionable feedback instead of burning a turn.
        click_sig = self._click_sig(cmd) if cmd.verb in ("click", "double", "el_press", "el_double") else None
        # TASKBAR RAW CLICK HARD GUARD (anti wrong-icon): raw X Y on taskbar often lands on the
        # ADJACENT icon (icons are ~17 grid units apart, models guess 15-30 units off).
        # Rule: for `click` (left/right, non-#id) whose target Y is on taskbar:
        #  1) If user task asks to open/switch to an app (PPT/微信/浏览器...) and we can match an
        #     already-open window -> do window focus_window directly (zero mouse icon guessing).
        #  2) Otherwise snap to the CLOSEST taskbar UIA button's exact live element (press #N)
        #     ONLY if within 12 grid units of it; else DENY and give exact button grid centres.
        if cmd.verb == "click" and frame is not None and not self.cfg.dry_run:
            _pxc, _pyc = self._approx_click_xy(cmd, frame)
            if _pxc is not None and _pyc is not None and _pyc > frame.height * 0.935:
                _raw_x_grid = (_pxc * 1000.0 / max(1, frame.width)) if self.space == NORM1000 else _pxc
                _raw_y_grid = (_pyc * 1000.0 / max(1, frame.height)) if self.space == NORM1000 else _pyc
                # Find taskbar buttons in this turn's UIA table (Elements)
                tb_btns = []
                if self.table is not None:
                    try:
                        for _n, _el in self.table.elements.items():
                            if str(_el.get('role') or '') not in ('button', 'Button'):
                                continue
                            _ecx = _el['x'] + _el['w'] / 2.0
                            _ecy = _el['y'] + _el['h'] / 2.0
                            _egy = _ecy * 1000.0 / max(1, frame.height)
                            if _egy < 935 or _egy > 1010:
                                continue
                            _egx = _ecx * 1000.0 / max(1, frame.width)
                            _lbl = str(_el.get('name') or _el.get('label') or '')
                            tb_btns.append((_n, _egx, _egy, _lbl, _el))
                    except Exception:
                        tb_btns = []
                # Determine target app keyword from user's actual instruction
                _task_raw = str(getattr(self, 'task', '') or '')
                _t_part = _task_raw.rsplit('【用户指令】', 1)[-1] if '【用户指令】' in _task_raw else _task_raw
                _t_part = re.split(r'【(?:自然回应|极速|鼠标|十字|自我|标准色)', _t_part)[0].strip()
                # If user's request is 'open / bring up <app>' and matches a taskbar button, use native window switch!
                _app_aliases = [
                    (('ppt', '演示文稿', 'powerpoint', '幻灯片'), ('powerpnt', 'powerpoint', '演示文稿'), '演示文稿'),
                    (('word', '文档'), ('winword', 'word', '文档'), 'Word'),
                    (('excel', '表格'), ('excel', '表格'), 'Excel'),
                    (('微信',), ('weixin', 'wechat', '微信'), '微信'),
                    (('edge', '浏览器'), ('msedge', 'edge', '浏览器'), '浏览器'),
                    (('chrome', '谷歌浏览器'), ('chrome',), 'Chrome'),
                    (('qq',), ('qq',), 'QQ'),
                    (('腾讯会议', '会议'), ('wemeetapp', 'wemeet', '腾讯会议'), '腾讯会议'),
                    (('记事本',), ('notepad', '记事本'), '记事本'),
                    (('zcode',), ('zcode',), 'ZCode'),
                ]
                _matched_win_name = None
                _matched_btn = None
                for _keys, _btnkeys, _winname in _app_aliases:
                    if any(k in _t_part.lower() for k in _keys):
                        # Match taskbar button label containing the alias
                        for (_bn, _bx, _by, _blbl, _bel) in tb_btns:
                            _bl = _blbl.lower()
                            if any(bk in _bl for bk in _btnkeys):
                                _matched_win_name = _winname
                                _matched_btn = (_bn, _bx, _by, _blbl, _bel)
                                break
                        if not _matched_btn and _winname != '浏览器':
                            _matched_win_name = _winname
                        break
                if _matched_win_name and _matched_btn is None:
                    # Try native window focus directly (also handles minimized windows)
                    try:
                        from .native_win import focus_window as _fw_tb
                        _wmsg = _fw_tb(_matched_win_name, dry_run=False)
                        if 'foreground=True' in str(_wmsg):
                            if assessment is not None:
                                assessment.cancel()
                            self._not_run(cmd)
                            await self.gate.finalize(cmd, Verdict('deny', 'replaced raw taskbar click with exact window focus'))
                            timing.dispatched_t = self.clock.now()
                            timing.extra['verdict'] = 'allow'
                            timing.extra['native_window_switch'] = True
                            self.confirmed.append(f'window "{_matched_win_name}" (ok, replaced blind taskbar click)')
                            self.feedback.append(
                                f'Instead of blind taskbar click ({round(_raw_x_grid)}), system directly brought the '
                                f'"{_matched_win_name}" window to front: {_wmsg}. VERIFY on screenshot that this IS the app '
                                f'user wanted before writing done. Do NOT click taskbar raw coordinates.'
                            )
                            self._log('taskbar_click_replaced_by_window', target=_matched_win_name, from_line=cmd.as_written)
                            self._finish_timing(timing)
                            return
                    except Exception as _ew:
                        self._log('taskbar_window_switch_err', error=str(_ew)[:200])
                # Choose taskbar button: prefer _matched_btn if given; otherwise nearest button ONLY if within 10 grid X
                _chosen = None
                if _matched_btn is not None:
                    _chosen = _matched_btn
                elif tb_btns:
                    _nearest = min(tb_btns, key=lambda b: abs(b[1] - _raw_x_grid))
                    if abs(_nearest[1] - _raw_x_grid) <= 9.0:
                        _chosen = _nearest
                if _chosen is not None:
                    # Replace with exact press #N on that UIA button (live element centre, never off by one icon)
                    _bn, _bx, _by, _blbl, _bel = _chosen
                    _new_cmd = Command('el_press', {'el': _bn, 'element': _bel, 'table': self.table.table if self.table else None},
                                       f'press #{_bn}', cmd.index, source=cmd.as_written)
                    self.print(f'  SNAPPED taskbar click {cmd.as_written} -> press #{_bn} ("{_blbl[:30]}")')
                    self.feedback.append(
                        f'Taskbar icon precision snap: your raw taskbar click ({round(_raw_x_grid)},{round(_raw_y_grid)}) '
                        f'was redirected to exact taskbar button `press #{_bn}` "{_blbl[:40]}" (centre @{round(_bx)},{round(_by)}). '
                        'Next time use press #N from Elements or window "AppName" for taskbar apps.'
                    )
                    await self._dispatch(_new_cmd, frame, timing, assessment) if False else None
                    # Replace cmd in-place and let normal el_press execution flow handle it below:
                    cmd = _new_cmd
                    click_sig = None
                else:
                    # Refuse blind taskbar spot & give exact button list
                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    await self.gate.finalize(cmd, Verdict('deny', 'blind taskbar coordinate refused'))
                    timing.dispatched_t = self.clock.now()
                    timing.extra['verdict'] = 'deny'
                    timing.extra['taskbar_blind_refused'] = True
                    _list_str = '; '.join(f'#{b[0]} "{b[3][:24]}" @{round(b[1])},{round(b[2])}' for b in tb_btns[:12])
                    _msg = (
                        f'REFUSED blind taskbar click at ({round(_raw_x_grid)},{round(_raw_y_grid)}): taskbar icons are narrow '
                        f'and your click missed the target icon (that spot is not any icon centre). '
                        f'Exact taskbar buttons on THIS screen: {_list_str or "(no taskbar UIA listed; use window AppName)"}. '
                        'DO NOT click raw coordinates on taskbar — use press #N on the exact app button above, or window "应用名".'
                    )
                    self.feedback.append(_msg)
                    self.confirmed.append(f'{cmd.as_written} (refused: blind taskbar spot)')
                    self._log('taskbar_blind_refused', line=cmd.as_written)
                    self._finish_timing(timing)
                    # Do NOT abort batch so a follow-up press #N or done in same batch can still run:
                    self._exec_abort_batch = None
                    return

        # Taskbar icon anti-rapid-click: clicking the same taskbar icon repeatedly toggles/minimizes or spawns windows.
        if cmd.verb in ("click", "el_press", "double") and frame is not None:
            _px_t, _py_t = self._approx_click_xy(cmd, frame)
            if _px_t is not None and _py_t is not None and _py_t > frame.height * 0.91:
                now_tb = time.monotonic()
                slot = str(int(_px_t // 48))
                last_tb = self._taskbar_clicks.get(slot, 0.0)
                if now_tb - last_tb < 8.0:
                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    await self.gate.finalize(cmd, Verdict("deny", "taskbar rapid-click guard"))
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "deny"
                    timing.extra["taskbar_guard"] = True
                    msg = ("You just clicked that taskbar icon a moment ago; clicking again will minimize it or open a duplicate window. "
                           "Do NOT click taskbar icons repeatedly: switch to an open window with window AppName, or launch an app/URL directly with open Target (only ONCE).")
                    self.feedback.append(msg)
                    self.confirmed.append(f"{cmd.as_written} (skipped: taskbar rapid-click)")
                    self.print("  SKIPPED taskbar rapid click")
                    self._finish_timing(timing)
                    return
                self._taskbar_clicks[slot] = now_tb

        # Light anti-spam: ONLY prevent exact duplicate click lines queued inside the SAME reply batch
        # (e.g. two identical `click 174 250` lines back-to-back in one model response). Across turns the model
        # is trusted to look at the new screenshot and click normally (re-clicking buttons, retrying missed clicks, etc.).
        if cmd.verb in ("click", "double", "el_press", "el_double"):
            cell = self._click_sig(cmd)
            cell_btn = (cell, str(cmd.args.get("button") or "left").lower()) if cell else None
            if cell_btn and cell_btn in self._turn_click_boxes:
                await self._reject_repeat_click(cmd, timing, assessment,
                    "Duplicate identical click line inside the SAME reply batch — you only need to click it ONCE per batch. Check the screenshot next turn before clicking again if needed.")
                return
            if cell_btn:
                self._turn_click_boxes.append(cell_btn)

        if click_sig:
            sig = click_sig
            changes_now = getattr(self.ring, "changes", None)
            if (
                sig
                and sig == self._last_ineff_sig
                and self._last_ineff_changes is not None
                and changes_now is not None
                and changes_now <= self._last_ineff_changes
                and getattr(self, "_ineff_streak", 0) >= 2  # allow normal 1-2 retries; block only 3rd+ rapid identical dead clicks
            ):
                self._not_run(cmd)
                if assessment is not None:
                    assessment.cancel()
                await self.gate.finalize(cmd, Verdict("deny", "same click changed nothing"))
                timing.dispatched_t = self.clock.now()
                timing.extra["verdict"] = "deny"
                timing.extra["ineffective_click"] = True
                self._ineff_streak = int(getattr(self, "_ineff_streak", 0)) + 1
                msg = self._last_ineff_msg or (
                    "That exact click did not change the screen. Do not click the same spot again: "
                    "re-read the screenshot, pick a different target/control, or use keyboard/accessibility."
                )
                self.feedback.append(msg)
                self.confirmed.append(f"{cmd.as_written} (skipped: same click, no screen change)")
                self.print(f"  SKIPPED {cmd.raw}: same click with no screen change")
                self._log("ineffective_click", line=cmd.raw, sig=sig)
                self._finish_timing(timing)
                return
        self._showed = True
        if cmd.verb == "inspect":
            self._inspected = True
        # Configure gate close-combo allowance & execute deterministic tab close when user explicitly asked.
        if sys.platform == "win32" and hasattr(self.gate, "close_combos") and hasattr(self.gate, "tab_only_close_combos"):
            from .browser_rules import user_allows_tab_close, is_pure_tab_close_task, execute_close_tab_intent
            _allow_tab_w = bool(user_allows_tab_close(str(getattr(self, "task", "") or "")))
            if _allow_tab_w and getattr(self, "_tab_w_combo_removed", False) is not True:
                # remove ONLY tab-closing combos from gate.close_combos (keep alt+f4 and ctrl+q!)
                _keep = []
                for c in self.gate.close_combos:
                    fs = frozenset(c)
                    if fs in self.gate.tab_only_close_combos:
                        continue
                    _keep.append(c)
                self._orig_close_combos = list(self.gate.close_combos)
                self.gate.close_combos = _keep
                self._tab_w_combo_removed = True
            elif not _allow_tab_w and getattr(self, "_tab_w_combo_removed", False):
                self.gate.close_combos = list(self._orig_close_combos)
                self._tab_w_combo_removed = False

            # Deterministic close-tab fast lane: pure close-tab instruction -> close locally once, no blind clicking.
            if is_pure_tab_close_task(str(getattr(self, "task", "") or "")) and not self.cfg.dry_run:
                if not getattr(self, "_pure_tab_close_done", False):
                    self._pure_tab_close_done = True
                    try:
                        _tc_msg = await asyncio.to_thread(execute_close_tab_intent, str(getattr(self, "task", "") or ""), False)
                    except Exception as _etc:
                        _tc_msg = f"关闭标签页异常: {_etc}"
                    if assessment is not None:
                        assessment.cancel()
                    self._not_run(cmd)
                    await self.gate.finalize(cmd, Verdict("deny", "handled by local deterministic close-tab"))
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "allow"
                    timing.extra["benign_click_skip"] = True
                    timing.extra["local_tab_close"] = True
                    self.confirmed.append(f"本地关标签: {_tc_msg[:100]} (ok)")
                    self.feedback.append(f"CLOSE TAB DONE LOCALLY (exact, code-verified): {_tc_msg} Do NOT click X on tabs or press more keys — if tabs closed as expected, immediately write done. If it closed wrong tab, tell user.")
                    self.print(f"  pure tab close handled locally: {_tc_msg[:120]}")
                    self._finish_timing(timing)
                    # Refuse remaining batch mutating lines gently (observe/done still allowed)
                    self._exec_abort_batch = "本地已完成关闭标签页，本批剩余其他鼠标/键盘步骤已跳过，请核对截图后直接写 done。"
                    return
            # Also: if model wrote `press ctrl+w` / `press ctrl+f4` while user_allows_tab_close -> route to deterministic close_tab helper (handles switching to playing tab when asked)
            if _allow_tab_w and cmd.verb == "press" and not self.cfg.dry_run:
                _ks_l = set(cmd.args.get("keys") or [])
                if ("w" in _ks_l or "f4" in _ks_l) and ("control" in _ks_l or "ctrl" in _ks_l):
                    if assessment is not None:
                        assessment.cancel()
                    self._not_run(cmd)
                    try:
                        _cw_msg = await asyncio.to_thread(execute_close_tab_intent, str(getattr(self, "task", "") or ""), False)
                    except Exception as _ecw:
                        _cw_msg = f"关标签失败: {_ecw}"
                    self._exec_abort_batch = None
                    self.confirmed.append(f"{cmd.as_written} -> 本地关标签: {_cw_msg[:80]} (ok)")
                    self.feedback.append(f"TAB CLOSE EXECUTED (code-verified): {_cw_msg} Verify on next screenshot and write done if user goal achieved.")
                    self._log("local_ctrl_w_close_tab", msg=_cw_msg[:120])
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "allow"
                    timing.extra["local_tab_close"] = True
                    self._finish_timing(timing)
                    return

        # DUPLICATE NAVIGATION & REPEATED NEW-TAB HARD GUARD (universal for any browser):
        # 1) Block 2nd+ `ctrl+t` in same task when target site is ALREADY open in tabs — switch to it instead.
        # 2) Block re-typing an already-navigated URL in this task — switch to existing tab instead.
        if sys.platform == "win32" and not self.cfg.dry_run and cmd.verb in ("press", "type", "open") and frame is not None:
            try:
                from .focus_track import foreground_hwnd as _fgh_b, window_hwnd_info as _wht_b
                from .tab_tracker import read_browser_tabs as _rbt_b, find_browser_hwnd as _fbh_b, switch_to_tab_index as _swt_b, BROWSER_EXES as _BEX_b
                from .browser_rules import normalize_url_key as _nuk, _latest_user_seg as _lus_b
                _fg_hb = _fgh_b()
                _, _ex_b = _wht_b(_fg_hb)
                _in_brw = _ex_b.lower().removesuffix(".exe") in _BEX_b
                _ks_now = set(cmd.args.get("keys") or []) if cmd.verb == "press" else set()
                _is_ctrl_t = cmd.verb == "press" and "t" in _ks_now and ("control" in _ks_now or "ctrl" in _ks_now) and len(_ks_now) == 2
                _user_says_newtab_ok = bool(re.search(r"(新建\s*\d+|多开|再建一个|新开.{0,4}标签)", _lus_b(str(getattr(self, "task", "") or ""))))
                if _is_ctrl_t and _in_brw:
                    _ct_cnt = int(getattr(self, "_ctrl_t_used_count", 0))
                    _tabs_now = await asyncio.to_thread(_rbt_b, _fg_hb)
                    _task_lower = _lus_b(str(getattr(self, "task", "") or "")).lower()
                    _already_target = [
                        (idx, t) for (idx, t) in enumerate(_tabs_now, start=1)
                        if (("bilibili" in _task_lower or "哔哩" in _task_lower or "b站" in _task_lower) and ("bilibili" in t["title"].lower() or "哔哩" in t["title"]))
                    ]
                    # Refuse 2nd+ ctrl+t in this task (unless user explicitly asked for multiple new tabs)
                    if (_ct_cnt >= 1 and not _user_says_newtab_ok) or (_already_target and _ct_cnt >= 0 and not _user_says_newtab_ok and not getattr(self, "_ever_navigated_this_task", False)):
                        if assessment is not None:
                            assessment.cancel()
                        self._not_run(cmd)
                        await self.gate.finalize(cmd, Verdict("deny", "duplicate new-tab prevention"))
                        timing.dispatched_t = self.clock.now()
                        timing.extra["verdict"] = "deny"
                        timing.extra["benign_click_skip"] = True
                        timing.extra["duplicate_ctrl_t_refused"] = True
                        if _already_target:
                            _pick_t = _already_target[0][0]
                            _pick_title = _already_target[0][1]["title"]
                            await asyncio.to_thread(_swt_b, _fg_hb, _pick_t, len(_tabs_now))
                            _sw_note = f'Switched to existing matching tab #{_pick_t} ("{_pick_title[:40]}") instead. '
                        else:
                            _sw_note = "Browser already has open tabs and you already created a new tab in this task. "
                        self.feedback.append(
                            f"CTRL+T NEW TAB BLOCKED (duplicate new-tab loop prevented): {_sw_note}"
                            f"Current open tabs: " + "; ".join(f"#{i} {t['title'][:28]}" for i, t in enumerate(_tabs_now, 1)[:8])
                            + ". Do NOT press ctrl+t again! Use the ALREADY OPEN tab or search within current page (ctrl+l in current tab if needed). "
                            "If your target is ALREADY playing/open in a tab, write done immediately."
                        )
                        self.confirmed.append(f"{cmd.as_written} (blocked: duplicate ctrl+t)")
                        self.print("  BLOCKED duplicate ctrl+t (reused existing tab)")
                        self._log("duplicate_ctrl_t_blocked", count=_ct_cnt)
                        self._finish_timing(timing)
                        # Do NOT abort whole batch if a harmless follow-up like done/press exists? Abort mutating lines to stop cascading ctrl+l:
                        self._exec_abort_batch = "Duplicate ctrl+t blocked; check current existing tab before doing anything else."
                        return
                    self._ctrl_t_used_count = _ct_cnt + 1
                # URL typing dedup: if model types a URL/host and we ALREADY navigated to this host in this task
                if cmd.verb == "type":
                    _txt_t = str(cmd.args.get("text") or "").strip()
                    _looks_url = bool(re.match(r"^(https?://)?([a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}(/.*)?$", _txt_t)) and len(_txt_t) < 150
                    if _looks_url and _in_brw:
                        _uk = _nuk(_txt_t)
                        _nav_keys = getattr(self, "_navigated_url_keys", set())
                        _site_root = _uk.split("/", 1)[0].replace("www.", "")
                        # Check if task is 'open site X' and X is already open in a tab or already typed
                        _already_nav = _uk in _nav_keys or any(k.endswith("/" + _uk) or k == _uk or _uk.startswith(k + "/") for k in _nav_keys)
                        # Also block typing pure domain homepage (like t.bilibili.com or bilibili.com) when that domain tab is already open in task
                        _domain_tabs = [ (i, t) for (i, t) in enumerate([], 1) ]
                        _tabs_b2 = await asyncio.to_thread(_rbt_b, _fg_hb)
                        _domain_in_tabs = [
                            (i, t) for (i, t) in enumerate(_tabs_b2, 1)
                            if _site_root in t["title"].lower() or (("哔哩" in _site_root or "bilibili" in _site_root) and ("哔哩" in t["title"] or "bilibili" in t["title"].lower()))
                        ]
                        if _already_nav and len(_nav_keys) >= 1:
                            if assessment is not None:
                                assessment.cancel()
                            self._not_run(cmd)
                            await self.gate.finalize(cmd, Verdict("deny", "duplicate URL navigation blocked"))
                            timing.dispatched_t = self.clock.now()
                            timing.extra["verdict"] = "deny"
                            timing.extra["benign_click_skip"] = True
                            self.feedback.append(
                                f"DUPLICATE NAVIGATION BLOCKED: you already typed/navigated to '{_txt_t}' in this task! "
                                f"Stop reopening the homepage in new tabs — look at the CURRENT page/tabs (you are already on the site) and perform the remaining goal (e.g. click 动态 -> click first video once). "
                                "Do NOT press Return to reload or open another tab for this URL."
                            )
                            self.confirmed.append(f"{cmd.as_written} (skipped: URL already navigated this task)")
                            self._log("duplicate_url_type_blocked", url=_uk)
                            self._finish_timing(timing)
                            self._exec_abort_batch = "Duplicate URL type skipped — stop reopening the homepage and act on current page."
                            return
                        _nav_keys.add(_uk)
                        self._navigated_url_keys = _nav_keys
                        self._ever_navigated_this_task = True
            except Exception:
                pass

        # Record pre-click browser tab list (read-only, thread) for detecting background-new-tab opens.
        if sys.platform == "win32" and not self.cfg.dry_run and cmd.verb in ("click", "press", "el_press", "el_double"):
            try:
                import asyncio as _aio_tt
                from .tab_tracker import find_browser_hwnd as _fbh, read_browser_tabs as _rbt
                from .focus_track import window_hwnd_info as _whi_t
                _is_linkish = True
                if cmd.verb in ("press",) and str(cmd.args.get("keys", "")).lower() not in ("return", "enter"):
                    _is_linkish = False  # only treat Return / element press as link activation
                if _is_linkish:
                    def _snap_tabs_bg():
                        try:
                            _bh = _fbh()
                            if not _bh:
                                return None, []
                            _fgw = self.executor.held if hasattr(self.executor, 'held') else None
                            # Only snapshot if foreground window IS that browser (avoid reading background browser when clicking desktop)
                            from .focus_track import foreground_hwnd as _fgh_t, window_hwnd_info as _whti_t
                            _fg_h = _fgh_t()
                            _, _fg_ex = _whti_t(_fg_h)
                            from .tab_tracker import BROWSER_EXES as _BEX
                            if _fg_ex.lower().removesuffix('.exe') not in _BEX:
                                return None, []
                            return _fg_h, _rbt(_fg_h)
                        except Exception:
                            return None, []
                    _bh_res, _tabs_res = await _aio_tt.wait_for(_aio_tt.to_thread(_snap_tabs_bg), timeout=0.9)
                    if _bh_res:
                        self._pre_click_tabs = _tabs_res
                        self._pre_click_browser_hwnd = _bh_res
            except Exception:
                self._pre_click_tabs = None

        # MAGNET SNAP FOR COLOUR SWATCHES: if user task wants a specific colour and this is a
        # left click landing on/near a colour palette, snap click pixel coords to exact target
        # swatch centre in local code (~20 ms). Prevents landing in gaps or on adjacent colours.
        if cmd.verb == "click" and frame is not None and str(cmd.args.get("button") or "left").lower() == "left" and int(cmd.args.get("count") or 1) == 1:
            try:
                import asyncio as _aio_sn
                from .colour_assist import snap_click_to_target_swatch as _sc_snap, _target_predicate as _tp_sn
                _task_s = str(getattr(self, "task", "") or "")
                if _task_s and _tp_sn(_task_s) is not None:
                    _sn_res = await _aio_sn.wait_for(
                        _aio_sn.to_thread(
                            _sc_snap, frame.jpeg,
                            (float(cmd.args.get("x", 0)), float(cmd.args.get("y", 0))),
                            frame.width, frame.height, _task_s, self.space,
                        ),
                        timeout=0.5,
                    )
                    if _sn_res is not None:
                        _nx, _ny, _why = _sn_res
                        _old_x, _old_y = cmd.args.get("x"), cmd.args.get("y")
                        _args_s = dict(cmd.args)
                        _args_s["x"], _args_s["y"] = int(round(_nx)), int(round(_ny))
                        _raw_s = f"click {_args_s['x']} {_args_s['y']} left"
                        cmd = Command("click", _args_s, _raw_s, cmd.index, source=_raw_s)
                        timing.extra["swatch_magnet_snap"] = _why
                        self.print(f"  SWATCH MAGNET SNAP: ({_old_x},{_old_y}) -> ({_args_s['x']},{_args_s['y']})")
                        self.feedback.append(f"SWATCH MAGNET SNAP APPLIED: your click was auto-adjusted ({_why}). Next screenshot must show the colour applied and palette closed.")
                        self._log("swatch_magnet_snap", from_xy=[_old_x, _old_y], to_xy=[_args_s["x"], _args_s["y"]], why=_why)
            except Exception:
                pass
        # ANTI-DUPLICATE-VIDEO / NEW-TAB GUARD: if we already verified a new tab opened from a link
        # click in this task, do NOT allow model to click the listing tab to go back and open it again.
        if sys.platform == "win32" and not self.cfg.dry_run and getattr(self, "_opened_target_items", None):
            _recent_open = [it for it in self._opened_target_items if time.monotonic() - it.get("t", 0) < 90.0]
            if _recent_open and cmd.verb in ("press", "click", "el_press") and self.table is not None:
                _dup_reason = None
                # (a) Pressing a tab element that is NOT our newly opened target tab (i.e. going back to list tab)
                _el_info = cmd.args.get("element") if isinstance(cmd.args.get("element"), dict) else None
                if cmd.verb == "el_press" and _el_info and str(_el_info.get("role") or "") == "tab":
                    _et_title = str(_el_info.get("title") or "")
                    _is_known_target_tab = any(_title_similar_simple(_et_title, it["title"]) >= 0.45 or _et_title in it.get("all_titles", []) for it in _recent_open)
                    # Also check if click is on tab strip y<40px (top browser tabs) while already having target open
                    if not _is_known_target_tab and not is_blank_new_tab_title_local(_et_title):
                        _dup_reason = f'blocked switching back to list tab [{_et_title[:40]}] — target content is ALREADY open in another tab!'
                # (b) Pressing the SAME link text again that produced an open tab
                elif cmd.verb == "el_press" and _el_info and str(_el_info.get("role") or "") in ("link", "listitem", "button"):
                    _et_title = str(_el_info.get("title") or "")
                    for it in _recent_open:
                        if _title_similar_simple(_et_title, it.get("source_label", "")) >= 0.65 and len(_norm_simple(_et_title)) >= 4:
                            _dup_reason = f'blocked clicking the same link [{_et_title[:40]}] again — it ALREADY opened in a new tab!'
                            break
                if _dup_reason:
                    self._not_run(cmd)
                    if assessment is not None:
                        assessment.cancel()
                    await self.gate.finalize(cmd, Verdict("deny", "duplicate new-tab protection"))
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "deny"
                    timing.extra["benign_click_skip"] = True
                    timing.extra["duplicate_tab_guard"] = True
                    self.feedback.append(
                        f"DUPLICATE TAB / VIDEO BLOCKED: {_dup_reason} Already opened: "
                        + "; ".join(f'"{it["title"][:45]}"' + ("(AUDIO PLAYING)" if it.get("is_playing") else "") for it in _recent_open)
                        + ". Look at the current screenshot: if your target video/page is open or playing, write done immediately and do NOT open it again. "
                        "Only switch tabs if user explicitly asked for another tab."
                    )
                    self.confirmed.append(f"{cmd.as_written} (skipped: target already opened in tab)")
                    self.print(f"  BLOCKED duplicate tab/link open: {_dup_reason[:90]}")
                    self._log("duplicate_tab_open_blocked", line=cmd.as_written)
                    self._finish_timing(timing)
                    return
        cmd = self._snap(cmd)
        # Cursor-tip precision: if model aims near the crosshair ring, snap to exact hotspot.
        try:
            if cmd.verb in ("click", "double", "move") and self.cursor is not None and frame is not None:
                _gx, _gy = self.cursor()
                _cpx = Mapping.for_frame(frame).to_shot(_gx, _gy)
                if _cpx is not None and "x" in cmd.args and "y" in cmd.args:
                    cx_m, cy_m = float(cmd.args["x"]), float(cmd.args["y"])
                    # Only snap when the model explicitly aimed right on the crosshair ring.
                    # A larger snap radius used to hijack clicks on adjacent colour swatches
                    # (only ~15 grid units apart) and pull them onto the old cursor spot.
                    _snap_r = max(4.0, 0.006 * frame.width)
                    if abs(cx_m - _cpx[0]) <= _snap_r and abs(cy_m - _cpx[1]) <= _snap_r:
                        args = dict(cmd.args)
                        args["x"], args["y"] = int(_cpx[0]), int(_cpx[1])
                        cmd = replace(cmd, args=args)
        except Exception:
            pass
        if cmd.verb == "clipboard":
            # Local patch: put a local csv/tsv/txt file's table text on the OS
            # clipboard (no input posted, no gate/executor involved).
            if assessment is not None:
                assessment.cancel()
            self._clipboard(cmd, timing)
            return
        if cmd.verb == "office":
            # Local patch (v20 rev2): deterministic Office COM automation (PPT shapes/sizes, Word text/tables, Excel cells)
            # Never quits Office apps; never closes documents. For closing apps use close "窗口名".
            if assessment is not None:
                assessment.cancel()
            from .office_win import run_office_op, parse_office_args

            def _do_office():
                cfg_o = parse_office_args(cmd.args.get("text", ""))
                if self.cfg.dry_run:
                    return f'dry run: would run office COM op {cfg_o.get("op")} {cfg_o.get("w", "")}x{cfg_o.get("h", "")}'
                return run_office_op(cfg_o)

            self._fast_action(cmd, timing, _do_office)
            if timing.extra.get("error"):
                # Keep the error out of raw timing dict fields but give planner a STRONG honest warning so it never claims success falsely.
                err_txt = str(timing.extra.get("error") or "office failed")
                self.feedback.append(f"OFFICE OPERATION FAILED — DO NOT WRITE done claiming success: {err_txt[:220]}. Explain or try another method, or ask user if blocked.")
                timing.extra["verdict"] = "allow"
            return
        if cmd.verb == "shell":
            # Local patch (v15): guarded local shell/code fast lane (no input
            # posted, no gate/executor involved; destructive commands refused).
            if assessment is not None:
                assessment.cancel()
            self._shell(cmd, timing)
            return
        if cmd.verb == "materials":
            # Local patch (v16): read one 资料夹 file (only when this task was
            # started with 资料夹 in the utterance; see materials.allowed()).
            if assessment is not None:
                assessment.cancel()
            self._materials(cmd, timing)
            return
        if cmd.verb in ("maximize", "restore", "fullscreen") and sys.platform == "win32":
            if assessment is not None:
                assessment.cancel()
            from .native_win import maximize_window, restore_window, fullscreen_browser
            if cmd.verb == "maximize":
                fn = lambda: maximize_window(cmd.args["text"], dry_run=bool(self.cfg.dry_run))
            elif cmd.verb == "restore":
                fn = lambda: restore_window(cmd.args["text"], dry_run=bool(self.cfg.dry_run))
            else:
                fn = lambda: fullscreen_browser(dry_run=bool(self.cfg.dry_run))
            self._fast_action(cmd, timing, fn)
            return
        if cmd.verb == "close" and sys.platform == "win32":
            # Safe close: graceful WM_CLOSE + NEVER click Save/Don't Save prompts ourselves.
            # If a save dialog appears, return SAVE_PROMPT_PENDING so planner stops & asks user.
            if assessment is not None:
                assessment.cancel()
            from .close_save import close_app_with_save_guard

            self._fast_action(
                cmd, timing, lambda: close_app_with_save_guard(cmd.args["text"]) if not self.cfg.dry_run else __import__("freefall.brain.native_win", fromlist=["close_window"]).close_window(cmd.args["text"], dry_run=True)
            )
            # Check last confirmed message for SAVE_PROMPT_PENDING: signal brain to pause immediately for user reply
            if self.confirmed and "SAVE_PROMPT_PENDING" in self.confirmed[-1]:
                self.feedback.clear()
                self.feedback.append(self.confirmed[-1])
                # Allow model 1 tiny turn only to emit say + stop (handled via prompt); also auto-mark flag
                self._save_prompt_pending = True
            return
        if cmd.verb == "open":
            # Hard dedup: never fire the exact same `open` twice in one task — a second open
            # spawns a new browser tab/window when the first is merely still loading.
            norm_target = " ".join(str(cmd.args.get("text") or "").lower().split())
            if norm_target in self._opened_targets:
                self._not_run(cmd)
                if assessment is not None:
                    assessment.cancel()
                timing.dispatched_t = self.clock.now()
                timing.extra["verdict"] = "deny"
                timing.extra["duplicate_open"] = True
                focused_msg = ""
                if sys.platform == "win32":
                    try:
                        from .native_win import focus_explorer, focus_window, explorer_windows
                        if norm_target in ("此电脑", "这台电脑", "我的电脑", "this pc", "资源管理器", "文件资源管理器", "文件夹"):
                            if explorer_windows():
                                focused_msg = " " + focus_explorer(dry_run=bool(self.cfg.dry_run)) + "."
                        else:
                            focused_msg = " " + focus_window(cmd.args.get("text") or "", dry_run=bool(self.cfg.dry_run)) + "."
                    except Exception:
                        pass
                msg = (f"You ALREADY opened {cmd.args.get('text')!r} earlier in this task. Do NOT repeat open — it spawns duplicate tabs/windows.{focused_msg} "
                       "If the window still is not visible, issue wait 800 and check the next screenshot; never press Win+E to open it again.")
                self.feedback.append(msg)
                self.confirmed.append(f"{cmd.as_written} (skipped: duplicate open in this task)")
                self.print(f"  SKIPPED {cmd.raw}: duplicate open prevented")
                self._log("duplicate_open_blocked", target=norm_target)
                self._finish_timing(timing)
                return
            self._opened_targets.add(norm_target)
        if cmd.verb == "open" and sys.platform == "win32":
            # Local patch: Windows CLI can open folders/files/URLs/apps itself.
            if assessment is not None:
                assessment.cancel()
            from .native_win import shell_open

            self._fast_action(
                cmd, timing, lambda: shell_open(cmd.args["text"], dry_run=bool(self.cfg.dry_run))
            )
            return
        if cmd.verb == "window" and sys.platform == "win32":
            # Local patch: focus an existing window instead of hunting taskbar icons.
            if assessment is not None:
                assessment.cancel()
            from .native_win import focus_window

            self._fast_action(
                cmd, timing, lambda: focus_window(cmd.args["text"], dry_run=bool(self.cfg.dry_run))
            )
            return
        if cmd.verb == "web":
            # Local patch: browser fast lane through BrowserSkill CLI (bsk).
            if assessment is not None:
                assessment.cancel()
            from .webbridge import run_web

            self._fast_action(
                cmd, timing, lambda: run_web(cmd.args, dry_run=bool(self.cfg.dry_run))
            )
            return
        if cmd.verb == "point":
            if assessment is not None:
                assessment.cancel()  # each line the pointer returns is gated on its own
            await self._point(cmd, timing, frame)
            return
        # A note belongs to the task at dispatch, even if the active task
        # changes while we wait for the client to accept the command. A CLI
        # run keeps its notes on its own task (note_task_id).
        note_task_id: int | None = None
        if cmd.verb == "note":
            if self.note_task_id is not None:
                note_task_id = self.note_task_id
            else:
                active = self.tasks.active()
                note_task_id = active.id if active else None
        if cmd.verb == "task":
            self._task_cmd(cmd)
        elif cmd.verb == "say":
            self.print(f'say: "{cmd.args["text"]}"')
            self.said.append(cmd.args["text"])
        elif cmd.verb in ("answer", "el_answer"):
            self.print(f"answer: {len(cmd.args['text'])} chars")
            self.said.append(cmd.args["text"])
        elif cmd.verb == "inspect":
            self._inspect(cmd, frame)
        elif cmd.verb == "done":
            self._done_summary = cmd.args["text"] or "done"

        if assessment is None:
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            plan = self._plan(cmd)
            assessment = asyncio.ensure_future(self.gate.assess(cmd, frame, context, **plan))
        mouse = cmd.verb in ("hold", "release") and cmd.args.get("key") == "mouse"
        hold_at = self._hold_points.pop(id(cmd), None) if mouse and cmd.verb == "hold" else None
        held = set(self.gate.held)  # restored if a stop skips this line after finalize
        if mouse and cmd.verb == "hold" and hold_at is None:
            # With no known point, a refused release could not move back to
            # where the button went down: refuse the hold instead.
            assessment.cancel()
            verdict = Verdict("deny", "hold mouse needs a move or click first, so a refused release can let go safely")
            self.feedback.append(
                f"{cmd.as_written} refused: move the pointer to the start point first (move X Y), then hold mouse."
            )
        else:
            verdict = await self._finalize(cmd, await assessment)
        timing.extra["verdict"] = verdict.action
        if verdict.fast:
            timing.extra["risk_backend"] = verdict.backend
        if verdict.risk is not None:
            timing.extra["risk"] = round(verdict.risk, 3)
            timing.extra["risk_ms"] = round(verdict.decision_ms or 0, 1)
            timing.extra["risk_backend"] = verdict.backend
        if verdict.action == "deny":
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)
            timing.dispatched_t = self.clock.now()
            self.confirmed.append(f"{cmd.as_written} (denied: {verdict.reason})")
            self.print(f"  DENIED {cmd.raw}: {verdict.reason}")
            self._finish_timing(timing)
            lets_go = cmd.verb == "release" and (
                cmd.args.get("key") == "mouse" or (cmd.args.get("key") == "all" and self._held_at is not None)
            )
            if lets_go:
                await self._release_where_pressed(cmd, timing, frame)
            elif mouse and cmd.verb == "hold":
                self._planned_held.discard("mouse")  # the button never went down
            self._not_run(cmd)  # the planned focus never happened
            self._stop_on_refused(cmd, f"{cmd.verb} denied")  # after the let-go above, which a stop would skip
            return
        self._send_to = None
        refocus_error = await self._refocus(cmd)
        if self._stopping():
            # Stopped while the gate ran (a decider call, a confirmation):
            # a stopped run sends nothing more.
            self._skip_stopped(cmd, timing, held)
            return
        refocus_error = refocus_error or await self._still_in_front(cmd)
        changes0 = getattr(self.ring, "changes", None)  # counted, not timed: see _settle
        seq0 = getattr(self.ring, "seq", None)
        if refocus_error:
            res = ExecResult(cmd, error=refocus_error)
        else:
            if cmd.verb in ("type", "el_type") and sys.platform == "win32" and not self.cfg.dry_run:
                t_txt = str(cmd.args.get("text") or "")
                is_meaningful = len(t_txt.strip()) >= 4 and not re.fullmatch(r"[\d.\s\-]+", t_txt.strip())
                now_t = time.monotonic()
                el_title = (cmd.args.get("element", {}).get("title", "") if isinstance(cmd.args.get("element"), dict) else "focused")
                dedup_key = (el_title, t_txt)
                last_tt = getattr(self, "_last_type_guard", {})
                prev_hit = last_tt.get(dedup_key, 0.0)
                if is_meaningful and t_txt and now_t - prev_hit < 20.0 and not re.search(r"追加|接着输入|再加|继续输入", str(getattr(self, "task", ""))):
                    self._not_run(cmd)
                    msg = (
                        f'Skipped duplicate type of {t_txt!r}: you ALREADY typed this exact text within the last 20s. '
                        "Do NOT type it again; verify via FOREGROUND NOW / screenshot or proceed to next step."
                    )
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "allow"
                    timing.extra["benign_click_skip"] = True
                    self.feedback.append(msg)
                    self.confirmed.append(f"{cmd.as_written} (skipped: duplicate type)")
                    self.print(f"  SKIPPED {cmd.raw}: already typed same text recently")
                    self._finish_timing(timing)
                    return
                last_tt[dedup_key] = now_t
                self._last_type_guard = last_tt
                if cmd.verb == "el_type":
                    try:
                        from ..act.events import plan_events as _plan_ev
                        from ..act.mapping import Mapping as _Map
                        from copy import deepcopy as _dc
                        sel_all = _plan_ev(Command("press", {"keys": ["ctrl", "a"]}, "press ctrl+a", 0), _Map.for_frame(frame), _dc(self.executor.held))
                        res_ev = ExecResult(cmd)
                        res_ev.events = sel_all
                        await self.executor._post_events(res_ev)
                        await asyncio.sleep(0.05)
                    except Exception:
                        pass
            # UNIVERSAL KEYBOARD INPUT FOCUS PROTECTION (applies to EVERY app, no site list):
            if cmd.verb in ("type", "press") and sys.platform == "win32" and not self.cfg.dry_run:
                _exp_hwnd = getattr(self, "_expected_input_hwnd", 0) or 0
                _exp_brw = bool(getattr(self, "_expected_is_browser", False))
                _do_check_kb = (cmd.verb == "type") or (cmd.verb == "press" and "return" in (cmd.args.get("keys") or ()) and _exp_hwnd)
                if _exp_hwnd and _do_check_kb:
                    try:
                        from .focus_track import foreground_hwnd as _fgh, ensure_focus_for_input, browser_has_text_focus
                        if _fgh() != _exp_hwnd:
                            ok_f, f_msg = ensure_focus_for_input(_exp_hwnd, is_browser_target=_exp_brw, timeout_s=1.6)
                            if not ok_f:
                                self._not_run(cmd)
                                if assessment is not None:
                                    assessment.cancel()
                                timing.dispatched_t = self.clock.now()
                                timing.extra["verdict"] = "allow"
                                timing.extra["benign_click_skip"] = True
                                timing.extra["focus_blocked_input"] = True
                                self.feedback.append(f"FOCUS SAFETY STOP: {f_msg}")
                                self.confirmed.append(f"{cmd.as_written} (blocked: focus mismatch)")
                                self.print(f"  SKIPPED {cmd.raw}: focus mismatch, refused blind keyboard input")
                                self._finish_timing(timing)
                                return
                            self.feedback.append(f_msg + "，现已正常输入。")
                        if cmd.verb == "type" and _exp_brw and not browser_has_text_focus():
                            from ..act.events import plan_events as _pe_kb
                            from ..act.mapping import Mapping as _Mp_kb
                            from copy import deepcopy as _dc_kb
                            ev_cl = _pe_kb(Command("press", {"keys": ["ctrl", "l"]}, "press ctrl+l", 0), _Mp_kb.for_frame(frame), _dc_kb(self.executor.held))
                            r_cl = ExecResult(cmd)
                            r_cl.events = ev_cl
                            await self.executor._post_events(r_cl)
                            await asyncio.sleep(0.12)
                            self.feedback.append("Focus was not in an input field -> focused browser address bar (Ctrl+L) first so text never triggers site hotkeys.")
                    except Exception:
                        pass

            res = await self.executor.execute(
                replace(cmd, args={**cmd.args, "ax_only": True}) if verdict.fast else cmd, frame
            )
        if res.error == STOPPED_BEFORE_SEND:
            self._skip_stopped(cmd, timing, held)  # the sink saw the stop before it posted
            return
        if verdict.fast and res.error and res.error.startswith(AX_FOCUS_FAILED):
            # The fast path assumed AX focus. The field refused it, and the
            # client did not fall back to a click or keys at the element's
            # centre (`ax_only`). Check the line the normal way (the decider,
            # and the user if it asks), then send it without the flag.
            self.print(f"  {cmd.raw}: AX focus failed, checking it the normal way")
            self._log("fast_path_fallback", line=cmd.raw)
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            again = await self.gate.assess(cmd, frame, context, allow_fast=False, **(plan or {}))
            verdict = await self._finalize(cmd, again)
            timing.extra["verdict"] = verdict.action
            timing.extra["risk_backend"] = verdict.backend
            if verdict.risk is not None:
                timing.extra["risk"] = round(verdict.risk, 3)
            if verdict.action == "deny":
                res = ExecResult(cmd, error=f"denied: {verdict.reason}")
            elif self._stopping():
                self._skip_stopped(cmd, timing, held)  # stopped during the re-check: no re-send
                return
            elif refocus_error := await self._refocus(cmd):  # the re-check may have asked
                res = ExecResult(cmd, error=refocus_error)
            elif self._stopping():
                self._skip_stopped(cmd, timing, held)
                return
            elif refocus_error := await self._still_in_front(cmd):
                res = ExecResult(cmd, error=refocus_error)
            else:
                res = await self.executor.execute(cmd, frame)
                if res.error == STOPPED_BEFORE_SEND:
                    self._skip_stopped(cmd, timing, held)
                    return
        timing.dispatched_t = res.posted_t if res.posted_t is not None else self.clock.now()
        if moves_focus(cmd):
            self._note_focus_moved()
        if res.error is None:
            await self._retarget(cmd)
        if mouse and res.error is None:
            self._held_at = hold_at if cmd.verb == "hold" else None
        elif cmd.verb == "release" and cmd.args.get("key") == "all" and res.error is None:
            self._held_at = None
        if cmd.verb in MUTATING:
            # The settle wait is for the last line sent, failed or not; the
            # no-change check is for the last line that succeeded (#263): its
            # post time, seq and change count always describe that one line.
            self._last_dispatch_t = timing.dispatched_t
            self._last_dispatch_client_t = res.posted_client_t
            if res.error is None:
                self._last_mutating_cmd, self._changes_at_mutation = cmd, changes0
                self._seq_at_mutation = seq0
                self._last_posted_client_t = res.posted_client_t
                if cmd.verb in ("click", "double", "el_press", "el_double"):
                    _px, _py = self._approx_click_xy(cmd, frame)
                    self._recent_click_pts.append((time.monotonic(), _px, _py))
                    if _px is not None and _py is not None and frame is not None:
                        if self.space == NORM1000:
                            self._last_click_grid = (round(_px * 1000.0 / max(1, frame.width), 1),
                                                     round(_py * 1000.0 / max(1, frame.height), 1))
                        else:
                            self._last_click_grid = (round(_px, 1), round(_py, 1))
                if cmd.verb == "click" and str(cmd.args.get("button") or "left").lower() == "right":
                    self._last_context_menu_t = time.monotonic()
                # v18 fixed (B9): only arm the same-click guard after the input
                # actually posted successfully; failed/stale clicks leave no
                # baseline that could block a later valid attempt.
                if click_sig and changes0 is not None:
                    self._ineff_streak = (int(getattr(self, '_ineff_streak', 0)) if getattr(self, '_last_ineff_sig', None) == click_sig else 0)
                    self._last_ineff_sig = click_sig
                    self._last_ineff_changes = changes0
                    self._last_ineff_msg = (
                        f"{cmd.raw} did not change the screen. Do not repeat the same click: "
                        "re-read the screenshot, choose another target/control, or use keyboard/accessibility."
                    )[:260]
        status = "ok" if res.error is None else f"error: {res.error}"
        if self.cfg.dry_run and res.events:
            status = "ok, simulated"
        if verdict.action == "confirm":
            status += ", would ask user" if self.cfg.dry_run else ""
        self.confirmed.append(f"{cmd.as_written} ({status})")
        self._report(cmd, res.events, verdict, timing)
        if cmd.verb == "note" and res.error is None:
            self.tasks.note_for(note_task_id, cmd.args["text"])
        if cmd.verb == "open" and res.error is None:
            # A URL names a resource, not the browser or mail app that handles it.
            if SCHEME.match(cmd.args["text"].strip()):
                self._opened = None
            else:
                self._opened = res.opened_app or cmd.args["text"]
        if res.error:
            timing.extra["error"] = res.error
            self._not_run(cmd)
            if cmd.verb in draw.ALL_DRAW_VERBS:
                self.draw_budget.release(cmd)  # not on screen: its kept slot is free
            self.feedback.append(f"{cmd.as_written} failed: {res.error}")
            # Stale element or click failure: batch failure barrier already skips remaining blind actions
            # in this reply while still allowing inspect/settle/done. Never hard-interrupt the whole run.
            self._stop_on_refused(cmd, f"{cmd.verb} failed: {res.error}")
        self._finish_timing(timing)

    def _stop_on_refused(self, cmd: Command, why: str) -> None:
        # A release counts too: a declined `release mouse` lets go where the
        # button went down, not where the plan dropped it.
        if self.stops_on_refused_line and (cmd.verb in MUTATING or cmd.verb == "release"):
            self.killswitch.trigger(why)

    async def _point(self, cmd: Command, timing: ActionTiming, frame: Frame) -> None:
        """Hand one instruction to the pointer lane; gate and run each line it returns."""
        timing.extra["verdict"] = "allow"
        if self.pointer is None:
            timing.dispatched_t = self.clock.now()
            timing.extra["error"] = "no_pointer"
            self.confirmed.append(f"{cmd.raw} (error: no pointer lane)")
            self.feedback.append(
                "point is unavailable here: it needs FREEFALL_POINTER and a client with a target app. "
                "Use click/move/scroll lines instead."
            )
            self._finish_timing(timing)
            return
        sub_index = 0

        async def dispatch(line: str) -> bool:
            nonlocal sub_index
            if self.killswitch.stopped or self.interrupted.is_set():
                return False
            f = self.ring.newest() or frame
            sub = parse_line(line, width=f.width, height=f.height)
            if not isinstance(sub, Command) or sub.verb == "point":
                return False
            sub_index += 1
            now = self.clock.now()
            t = ActionTiming(timing.turn, timing.index, f"{line}  [point {sub_index}]", f.t, now, now, now, now)
            self.print(f"  point -> {line}")
            try:
                await self._dispatch(sub, t, f)
            except Exception:
                # The pointer lane may swallow it (Dexter's sender does): a
                # line that raised is a failed line, so the run stops.
                if self.stops_on_refused_line:
                    self.killswitch.trigger(f"{line} inside {cmd.raw} failed with an error")
                raise
            last = self.timings[-1] if self.timings else None
            ok = last is t and t.extra.get("verdict") != "deny" and not t.extra.get("error")
            if not ok and self.stops_on_refused_line:
                self.killswitch.trigger(f"{line} inside {cmd.raw} was denied or failed")
            return ok

        instruction = cmd.args["text"]
        self.print(f"point: {instruction!r} -> {self.pointer.name}")
        result = await self.pointer.point(
            instruction,
            frames=self.ring,
            dispatch=dispatch,
            should_stop=lambda: self.killswitch.stopped or self.interrupted.is_set(),
            stop_after_press=self.cfg.dry_run,
        )
        timing.dispatched_t = self.clock.now()
        summary = result.summary()
        self.print(f"  {summary}")
        self.confirmed.append(f"{cmd.raw} ({summary})")
        if result.status not in ("done", "pressed"):
            self.feedback.append(f"{cmd.raw} ended: {result.status} {result.detail}".strip())
        if result.status in ("error", "stopped"):
            timing.extra["error"] = f"point_{result.status}"
        self._log(
            "point",
            instruction=instruction,
            status=result.status,
            detail=result.detail,
            steps=result.steps,
            step_ms=[round(v, 1) for v in result.step_ms],
            inference_ms=[round(v, 1) for v in result.inference_ms],
            setup_ms=round(result.setup_ms, 1),
            first_press_ms=result.first_press_ms,
            lines=result.lines,
        )
        self.last_point = result
        self._finish_timing(timing)

    def _report(self, cmd: Command, events: list[OSEvent], verdict: Verdict, timing: ActionTiming) -> None:
        gate = verdict.action
        if verdict.risk is not None:
            gate += f" risk={verdict.risk:.2f} ({verdict.backend}, {verdict.decision_ms:.0f} ms)"
        if verdict.fast or verdict.action == "confirm":
            gate += f" [{verdict.reason}]"
        evs = " ".join(e.describe() for e in events if e.kind != "sleep")
        if self.cfg.show_events and evs:
            prefix = "would post" if self.cfg.dry_run else "posted"
            self.print(f"  {prefix}: {evs}")
        self.print(f"  gate: {gate} | {timing.format()}")

    def _approx_click_xy(self, cmd: Command, frame: Frame) -> tuple[float | None, float | None]:
        try:
            if cmd.verb in ("el_press", "el_double"):
                el = cmd.args.get("element") or {}
                cx = float(el.get("x", 0)) + float(el.get("w", 0)) / 2
                cy = float(el.get("y", 0)) + float(el.get("h", 0)) / 2
                # el coordinates are stored on grid (norm1000) or shot px; normalize
                if self.space == NORM1000:
                    return cx * max(1, frame.width) / 1000.0, cy * max(1, frame.height) / 1000.0
                return cx, cy
            a = cmd.args
            x, y = float(a.get("x", 0)), float(a.get("y", 0))
            if self.space == NORM1000:
                return x * max(1, frame.width) / 1000.0, y * max(1, frame.height) / 1000.0
            return x, y
        except Exception:
            return None, None

    async def _reject_repeat_click(self, cmd: Command, timing: ActionTiming, assessment, reason: str) -> None:
        if getattr(self, "_turn_actions", None) and self._turn_actions and self._turn_actions[-1] == cmd.as_written:
            self._turn_actions.pop()  # skipped lines must not count toward stuck-repeat streak
        self._not_run(cmd)
        if assessment is not None:
            assessment.cancel()
        await self.gate.finalize(cmd, Verdict("deny", "repeat-click guard"))
        timing.dispatched_t = self.clock.now()
        timing.extra["verdict"] = "deny"
        timing.extra["anti_spam"] = True
        self.feedback.append(reason)
        self.confirmed.append(f"{cmd.as_written} (skipped: repeat-click guard)")
        self.print(f"  SKIPPED {cmd.raw}: {reason[:100]}")
        self._log("anti_spam_skip", line=cmd.raw)
        self._finish_timing(timing)

    def _finish_timing(self, timing: ActionTiming) -> None:
        self.timings.append(timing)

    def _task_cmd(self, cmd: Command) -> None:
        op = cmd.args["op"]
        if op == "add":
            t = self.tasks.add(cmd.args["text"])
            if self.note_task_id is not None and t.status == "active":
                self.note_task_id = t.id
            self.feedback.append(f"task #{t.id} added ({t.status})")
        elif op == "activate":
            ok = self.tasks.activate(cmd.args["id"])
            if self.note_task_id is not None and ok:
                self.note_task_id = ok.id
            self.feedback.append(f"task #{cmd.args['id']} {'activated' if ok else 'not found'}")
        elif op == "done":
            ok = self.tasks.done(cmd.args["id"])
            self.feedback.append(f"task #{cmd.args['id']} {'done' if ok else 'not found'}")

    def _fast_action(self, cmd: Command, timing: ActionTiming, fn) -> None:
        """Local patch: run one fast local action (open/window/web) without input."""
        timing.dispatched_t = self.clock.now()
        changes0 = getattr(self.ring, "changes", None)
        seq0 = getattr(self.ring, "seq", None)
        try:
            msg = fn()
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            timing.extra["error"] = err
            self.confirmed.append(f"{cmd.as_written} (error: {err})")
            self.feedback.append(f"{cmd.as_written} failed: {err}")
            self.print(f"  {cmd.verb} failed: {err[:160]}")
            self._log(f"{cmd.verb}_error", line=cmd.as_written, error=err[:500])
            self._finish_timing(timing)
            return
        timing.extra["verdict"] = "allow"
        self.confirmed.append(f"{cmd.as_written} (ok)")
        self.feedback.append(msg)
        # Universal expected-input-target tracking (ALL apps)
        if cmd.verb in ("open", "window") and not self.cfg.dry_run:
            try:
                from .focus_track import foreground_hwnd, browser_windows
                fg_after = foreground_hwnd()
                if cmd.verb == "window":
                    self._expected_input_hwnd = fg_after
                    self._expected_is_browser = False
                else:
                    tgt_s = str(cmd.args.get("text", ""))
                    is_url = tgt_s.lower().startswith(("http://", "https://"))
                    self._expected_input_hwnd = fg_after
                    # Check foreground exe to know if it's a browser
                    from .focus_track import window_hwnd_info, BROWSER_EXES
                    _tt, _ex = window_hwnd_info(fg_after)
                    self._expected_is_browser = is_url or (_ex in BROWSER_EXES)
            except Exception:
                pass
        self.print(f"  {cmd.verb}: {msg[:140].replace(chr(10), ' ')}")
        self._log(cmd.verb, line=cmd.as_written)
        # v18 fixed: fast actions (open/window/web) are mutating UI actions
        # too; give _settle/_watch the same tracking as executor lines.
        if not self.cfg.dry_run and cmd.verb in MUTATING:
            self._last_dispatch_t = timing.dispatched_t
            self._last_dispatch_client_t = None
            self._last_mutating_cmd = cmd
            self._changes_at_mutation = changes0
            self._seq_at_mutation = seq0
            self._last_posted_client_t = None
        self._finish_timing(timing)

    def _clipboard(self, cmd: Command, timing: ActionTiming) -> None:
        """Local patch: load a local csv/tsv/txt table onto the clipboard."""
        from .clipfile import put_file_on_clipboard

        spec = cmd.args.get("text", "")
        timing.dispatched_t = self.clock.now()
        try:
            msg = put_file_on_clipboard(spec, dry_run=bool(self.cfg.dry_run))
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            timing.extra["error"] = err
            self.confirmed.append(f"{cmd.as_written} (error: {err})")
            self.feedback.append(f"{cmd.as_written} failed: {err}")
            self.print(f"  clipboard failed: {err}")
            self._log("clipboard_error", path=spec, error=err)
            self._finish_timing(timing)
            return
        timing.extra["verdict"] = "allow"
        self.confirmed.append(f"{cmd.as_written} (ok)")
        self.feedback.append(msg)
        self.print(f"  clipboard: {msg}")
        self._log("clipboard", path=spec)
        self._finish_timing(timing)

    MAX_SHELL_CALLS = 8

    def _materials(self, cmd: Command, timing: ActionTiming) -> None:
        """Local patch (v16): read one file from the user's 资料夹.

        Only allowed when the daemon saw 资料夹 in the user's utterance and
        passed FREEFALL_MATERIALS_OK=1; otherwise refused with a short
        message. Content comes back as data (wrapped) for the next turn."""
        from .materials import read_material

        spec = cmd.args.get("text", "")
        timing.dispatched_t = self.clock.now()
        try:
            msg = read_material(spec, dry_run=bool(self.cfg.dry_run))
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            timing.extra["error"] = err
            shown = f"materials {spec.strip()[:60]}"
            self.confirmed.append(f"{shown} (error: {err[:120]})")
            self.feedback.append(f"{shown} failed: {err}")
            self.print(f"  materials failed: {err[:300]}")
            self._log("materials_error", error=err[:300])
            self._finish_timing(timing)
            return
        timing.extra["verdict"] = "allow"
        shown = f"materials {spec.strip()[:60]}"
        self.confirmed.append(f"{shown} (ok)")
        self.feedback.append(msg)
        self.print(f"  materials: {msg[:200]}")
        self._log("materials", chars=len(msg))
        self._finish_timing(timing)

    def _shell(self, cmd: Command, timing: ActionTiming) -> None:
        """Local patch (v15): run one guarded shell/code command line locally.

        Simple/medium deterministic work (python-docx / openpyxl / python-pptx
        output, listing files, reading text, arithmetic) runs here in the
        Desktop folder with a 40 s timeout; delete/system/download commands
        are refused by shell_win.check_shell(). Output comes back as Feedback
        for the next turn."""
        from .shell_win import run_shell

        text = cmd.args.get("text", "")
        timing.dispatched_t = self.clock.now()
        try:
            self._shell_calls += 1
            if self._shell_calls > self.MAX_SHELL_CALLS:
                raise ValueError(
                    f"too many shell commands this task (max {self.MAX_SHELL_CALLS}); finish with the files you have"
                )
            msg = run_shell(text, dry_run=bool(self.cfg.dry_run))
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
            timing.extra["error"] = err
            shown = f"shell {text.strip()[:120]}"
            self.confirmed.append(f"{shown} (error: {err[:120]})")
            self.feedback.append(f"{shown} failed: {err}")
            self.print(f"  shell failed: {err[:300]}")
            self._log("shell_error", error=err[:300])
            self._finish_timing(timing)
            return
        timing.extra["verdict"] = "allow"
        shown = f"shell {text.strip()[:120]}"
        self.confirmed.append(f"{shown} (ok)")
        self.feedback.append(msg)
        self.print(f"  shell: {msg[:300]}")
        self._log("shell", chars=len(msg))
        self._finish_timing(timing)

    def _inspect(self, cmd: Command, frame: Frame) -> None:
        """Crop the region from the newest frame for the next turn, plus AX info."""
        from io import BytesIO

        from PIL import Image

        a = cmd.args
        left, top = max(0, a["x"]), max(0, a["y"])
        right, bottom = min(frame.width, a["x"] + a["w"]), min(frame.height, a["y"] + a["h"])
        if right <= left or bottom <= top:
            self.feedback.append("inspect failed: region outside the screenshot")
            return
        box = (left, top, right, bottom)
        try:
            img = Image.open(BytesIO(frame.jpeg))
            crop = img.crop(box)
            scale = min(4.0, 640 / max(crop.width, crop.height, 1))
            if scale > 1:
                crop = crop.resize((int(crop.width * scale), int(crop.height * scale)))
            crop = crop.convert("RGB")
            grid_label = ""
            cursor_grid = None
            cpx = self._cursor_px(frame)
            if cpx is not None:
                if self.space == NORM1000:
                    cursor_grid = (round(cpx[0] * 1000.0 / max(1, frame.width)),
                                   round(cpx[1] * 1000.0 / max(1, frame.height)))
                else:
                    cursor_grid = (int(round(cpx[0])), int(round(cpx[1])))
            try:
                from .zoomgrid import add_grid_overlay
                crop = add_grid_overlay(crop, box, frame.width, frame.height, cursor_grid=cursor_grid)
                grid_label = str(getattr(crop, "info", {}).get("grid_label") or "")
            except Exception:
                pass
            buf = BytesIO()
            crop.save(buf, "JPEG", quality=85)
            self.extra_images.append(
                Frame(jpeg=buf.getvalue(), width=crop.width, height=crop.height, t=frame.t,
                      label=f"inspect {box}", meta={"grid_label": grid_label} if grid_label else {})
            )
        except Exception as exc:
            self.feedback.append(f"inspect failed: {exc}")
            return
        if self.ax_chain and frame.display is not None:
            # The right and bottom edges are exclusive. Mapping uses pixel centers.
            gx, gy = Mapping.for_frame(frame).to_global((left + right - 1) / 2, (top + bottom - 1) / 2)
            try:
                chain = self.ax_chain(gx, gy)
            except Exception:
                chain = []
            if chain:
                self.feedback.append(f"AX at inspect {box} center: " + " < ".join(e.label() for e in chain[:3]))
        # Local patch (v12): name the controls that sit inside the inspected
        # region (same ids as this turn's Elements list) so the model can use
        # press #N / click #N or read the exact @x,y instead of only eyeballing
        # the zoomed grid.
        table = self.table
        if table is not None and len(table):
            inside = []
            for n, el in table.elements.items():
                cx, cy = el["x"] + el["w"] / 2.0, el["y"] + el["h"] / 2.0
                if left <= cx < right and top <= cy < bottom:
                    if self.space == NORM1000:
                        px = round(cx * 1000 / max(1, frame.width))
                        py = round(cy * 1000 / max(1, frame.height))
                    else:
                        px, py = int(round(cx)), int(round(cy))
                    inside.append(f"#{n} {element_describe(el)} @{px},{py}")
            if inside:
                self.feedback.append(
                    "Elements inside this inspect region (same ids as the Elements list): "
                    + "; ".join(inside[:12])
                )

    async def _check_and_activate_new_tab(self, timing: ActionTiming) -> None:
        """After settle/wait: check browser tab list vs pre-click snapshot.

        If our link click opened a BACKGROUND new tab (pixels of current page unchanged),
        auto-activate that new tab and record its title so planner never re-opens it.
        """
        if sys.platform != "win32" or self.cfg.dry_run:
            return
        before = getattr(self, "_pre_click_tabs", None)
        bh = int(getattr(self, "_pre_click_browser_hwnd", 0) or 0)
        self._pre_click_tabs = None  # consume once so repeated settles don't re-trigger
        if not before or not bh:
            return
        try:
            from .tab_tracker import read_browser_tabs, diff_new_tabs, switch_to_tab_index, task_is_media_or_link_open
            task_s = str(getattr(self, "task", "") or "")
            if not task_is_media_or_link_open(task_s):
                return
            after = await asyncio.wait_for(asyncio.to_thread(read_browser_tabs, bh), timeout=1.2)
            if len(after) <= len(before):
                # No new tab by count; also ignore
                return
            new_tabs = diff_new_tabs(before, after)
            if not new_tabs:
                return
            # Filter out pure blank new tabs only if none have meaningful title
            non_blank = [t for t in new_tabs if not is_blank_new_tab_title_local(t.get("title") or "")]
            target_tab = non_blank[0] if non_blank else new_tabs[0]
            # Check if a tab is ALREADY playing audio (target video started)
            playing_tab = next((t for t in after if t.get("is_playing")), None)
            switched_to = None
            if playing_tab is not None:
                # A tab is actively playing audio! Ensure THAT tab is foreground (it usually is or background)
                # Do NOT steal focus from active tab unless current selected tab is the old list page and playing tab is new
                if not playing_tab.get("is_selected"):
                    ok_sw = await asyncio.to_thread(switch_to_tab_index, bh, playing_tab["index"], len(after))
                    switched_to = playing_tab
            else:
                # If the new tab is not currently selected and none other is selected unexpectedly, switch to it
                is_sel = bool(target_tab.get("is_selected"))
                if not is_sel:
                    ok_sw = await asyncio.to_thread(switch_to_tab_index, bh, target_tab["index"], len(after))
                    # Refresh tabs after switching to get real loaded title
                    after_ref = await asyncio.wait_for(asyncio.to_thread(read_browser_tabs, bh), timeout=1.2)
                    for t in after_ref:
                        if t["index"] == target_tab["index"]:
                            target_tab = t
                            break
            title_now = str(target_tab.get("title") or "")
            # Record source label of the pre-click command if link text known
            src_label = ""
            prev_cmd = self._last_mutating_cmd
            if prev_cmd is not None and isinstance(prev_cmd.args.get("element"), dict):
                src_label = str(prev_cmd.args["element"].get("title") or "")
            self._opened_target_items.append({
                "title": title_now,
                "all_titles": [t.get("title", "") for t in after],
                "is_playing": bool(target_tab.get("is_playing")) or playing_tab is not None,
                "t": time.monotonic(),
                "source_label": src_label,
            })
            if len(self._opened_target_items) > 8:
                self._opened_target_items = self._opened_target_items[-8:]
            timing.extra["new_tab_activated"] = title_now
            msg = (
                f'NEW TAB DETECTED & ACTIVATED (local code verified via browser tab list, NOT pixels): '
                f'your previous click DID open a new tab ("{title_now[:60]}").'
            )
            if switched_to is not None:
                msg += " System has ALREADY switched the browser to that new tab so you can see it now."
            else:
                msg += " It is now open in the browser tab bar."
            msg += (
                " DO NOT go back to the list/home tab and DO NOT click that link/card again — doing so opens a DUPLICATE! "
                "Check the current screenshot: once the page/video is visible and playing/loaded, write done with a short summary."
            )
            self.feedback.append(msg)
            # STOP remaining lines in the SAME batch immediately so `ctrl+tab` / `window` / clicks cannot switch away!
            self._exec_abort_batch = f"New tab opened and activated ('{title_now[:35]}'); remaining batch lines skipped so we do not switch away from it. Verify screenshot and write done."
            self._turn_mutated = True
            self.print(f"  new tab verified via UIA tab list: [{title_now[:40]}] (switched={switched_to is not None})")
            self._log("background_new_tab_activated", title=title_now[:80])
        except Exception as exc:
            self._log("tab_check_error", error=str(exc)[:160])

    async def _do_settle(self, timeout_ms: int, timing: ActionTiming) -> None:
        """Cerebellum primitive (like dsh-preset-cua wait_settle): return as soon as
        the screen has reacted and gone quiet (~130 ms), instead of a blind sleep."""
        timeout_s = max(0.2, min(timeout_ms, 6000) / 1000.0)
        start_m = time.monotonic()
        deadline = start_m + timeout_s
        quiet_s = 0.13
        min_early = min(0.10, timeout_s * 0.2)
        saw_change = False
        last_change_m = start_m
        last_changes = getattr(self.ring, "changes", 0)
        prev_cmd = self._last_mutating_cmd
        prev_verb = getattr(prev_cmd, "verb", "") if prev_cmd is not None else ""
        fg_t0 = ""
        try:
            from .native_win import foreground_window_desc
            fg_t0 = foreground_window_desc()
        except Exception:
            pass
        # App launches / windows switching often take >0.4s before first paint: don't bail early
        early_bail_s = min(timeout_s, 1.5) if prev_verb in ("open", "window") else min(timeout_s, 0.35)
        while time.monotonic() < deadline:
            if self.killswitch.stopped or self.interrupted.is_set():
                break
            c = getattr(self.ring, "changes", last_changes)
            now_m = time.monotonic()
            if c != last_changes:
                last_changes = c
                last_change_m = now_m
                saw_change = True
            elapsed_m = now_m - start_m
            quiet_m = now_m - last_change_m
            # Screen changed and has been quiet for 130ms -> ready immediately
            if saw_change and quiet_m >= quiet_s and elapsed_m >= min_early:
                elapsed_ms = int((time.monotonic() - start_m) * 1000)
                timing.extra["verdict"] = "allow"
                timing.extra["settled_ms"] = elapsed_ms
                self.confirmed.append(f"{timing.command} (ok, {elapsed_ms}ms)")
                self.feedback.append(f"Screen settled ({elapsed_ms} ms).")
                self.print(f"  settle: settled in {elapsed_ms} ms")
                self._finish_timing(timing)
                await self._check_and_activate_new_tab(timing)
                return
            # Screen never changed at all: don't burn the full timeout on a no-op
            # Foreground window changed (app opened & came to front): give 150ms extra settle then go
            if prev_verb in ("open", "window") and elapsed_m >= 0.4 and elapsed_m < early_bail_s:
                try:
                    from .native_win import foreground_window_desc as _fgd
                    if _fgd() != fg_t0:
                        last_change_m = time.monotonic() - 0.05  # treat as change so quiet check triggers
                        saw_change = True
                        early_bail_s = min(early_bail_s, elapsed_m)
                except Exception:
                    pass
            if not saw_change and elapsed_m >= early_bail_s:
                elapsed_ms = int(elapsed_m * 1000)
                timing.extra["verdict"] = "allow"
                self.confirmed.append(f"{timing.command} (ok, quiet {elapsed_ms}ms)")
                self.feedback.append(
                    f"No new screen change within {elapsed_ms} ms. "
                    "If this step was expected to open a window or navigate, check the current screenshot before clicking further."
                )
                self.print(f"  settle: quiet (no change) after {elapsed_ms} ms")
                self._finish_timing(timing)
                await self._check_and_activate_new_tab(timing)
                return
            await asyncio.sleep(0.04)
        elapsed_ms = int((time.monotonic() - start_m) * 1000)
        timing.extra["verdict"] = "allow"
        self.confirmed.append(f"{timing.command} (timeout {elapsed_ms}ms, proceeding)")
        self.feedback.append(f"settle waited up to {timeout_ms} ms; screen still changing or max timeout reached.")
        self.print(f"  settle: timeout after {elapsed_ms} ms")
        self._finish_timing(timing)
        await self._check_and_activate_new_tab(timing)

    def _text_in_table(self, table, needle: str) -> bool:
        if table is None or not getattr(table, "elements", None):
            return False
        nl = needle.lower()
        for el in table.elements.values():
            title = str(el.get("title") or "") + " " + str(el.get("value") or "")
            if nl in title.lower():
                return True
        return False

    async def _do_waitfor(self, text: str, timing: ActionTiming) -> None:
        """Cerebellum primitive: poll local UIA elements (no LLM round-trip) until
        `text` appears on screen; on timeout, abort the remaining batch steps."""
        # Optional trailing timeout in ms is parsed into timing.extra via args, else default 2500
        timeout_ms = int(timing.extra.get("waitfor_timeout_ms") or 2500)
        timeout_s = max(0.3, min(timeout_ms, 6000) / 1000.0)
        start_m = time.monotonic()
        deadline = start_m + timeout_s
        poll_i = 0
        found = self._text_in_table(self.table, text)
        while not found and time.monotonic() < deadline:
            if self.killswitch.stopped or self.interrupted.is_set() or self._exec_abort_batch is not None:
                break
            await asyncio.sleep(0.15)
            poll_i += 1
            frame = self.ring.newest()
            if frame is None:
                continue
            # Rescan UIA every 150ms; if foreground is NOT the browser (e.g. ZCode stayed focused
            # after open URL), ALSO scan visible Edge/Chrome/Firefox windows so we don't falsely time out.
            try:
                from .uia_win import element_table as _uia_t
                t = await asyncio.wait_for(
                    self._run_uia_guarded(_uia_t, frame, self.space), timeout=0.8
                )
                found = self._text_in_table(t, text)
                if t is not None:
                    self.table = t
                if not found and sys.platform == "win32":
                    found = await asyncio.to_thread(_scan_browser_windows_for_text, text)
            except Exception:
                pass
        elapsed_ms = int((time.monotonic() - start_m) * 1000)
        timing.dispatched_t = self.clock.now()
        if found:
            timing.extra["verdict"] = "allow"
            self.confirmed.append(f'{timing.command} (ok, found in {elapsed_ms}ms)')
            self.feedback.append(f'waitfor "{text}": appeared ({elapsed_ms} ms).')
            self.print(f'  waitfor: found "{text}" in {elapsed_ms} ms')
        else:
            timing.extra["verdict"] = "deny"
            timing.extra["error"] = f'waitfor timeout: "{text}" not found within {timeout_ms} ms'
            self.feedback.append(
                f'waitfor "{text}" TIMED OUT after {elapsed_ms} ms (text not found in current UI controls). '
                "Remaining batch steps were skipped. Inspect the new screenshot to see where the screen actually is."
            )
            self.print(f'  waitfor: NOT FOUND "{text}" after {elapsed_ms} ms')
        self._finish_timing(timing)

    def _response_timeout_for(self, cmd: Command | None) -> float:
        """v18 fixed: shared settle/watcher timeout by action type."""
        wait_s = self.cfg.app_response_timeout_s
        if cmd is not None:
            if cmd.verb in ("open", "window", "close", "maximize", "restore", "fullscreen", "web"):
                wait_s = max(wait_s, 0.8)
            elif cmd.verb in ("press", "el_press", "el_double"):
                wait_s = max(wait_s, 0.9)
        return wait_s

    # -------------------------------------------------------------- app watch
    async def _watch_app_response(self, timing: ActionTiming, cmd: Command | None = None) -> None:
        if timing.dispatched_t is None:
            return
        f = await self.ring.wait_change_after(timing.dispatched_t, self._response_timeout_for(cmd))
        if f is not None:
            timing.app_response_t = f.t
            timing.extra["app_frame_seq"] = f.seq

    # ------------------------------------------------------------------- turn
    async def _wait_frames(self) -> str | None:
        """While the client holds screen frames, no turn starts: the newest
        frame is from before the hold and may be stale. Once frames flow
        again, wait for one newer than the hold. Returns the reason when the
        run gives up (frames_held_max_s, or a stop)."""
        held = self.frames_held() if self.frames_held else None
        if held is None:
            frame = self.ring.newest()
            if self.frame_ready is None or frame is None or self.frame_ready(frame):
                return None
        reason, since = held or ("waiting for a fresh frame after capture resumed", self.clock.now())
        self.print(f"waiting: the app is holding screen frames ({reason})")
        self._log("frames_held", reason=reason)
        deadline = self.clock.now() + self.cfg.frames_held_max_s
        while self.frames_held and (held := self.frames_held()) is not None:
            reason, since = held
            if self.clock.now() >= deadline or self.killswitch.stopped:
                return reason
            await asyncio.sleep(0.1)
        # A clear just before the deadline still gets a fair wait. A session
        # knows which generation a frame belongs to, even across clock ties
        # or a restarted capture sequence; other callers keep the time check.
        fresh = await self.ring.wait_for(
            lambda f: (
                self.killswitch.stopped
                or (
                    not (self.frames_held and self.frames_held())
                    and (self.frame_ready(f) if self.frame_ready else f.t > since)
                )
            ),
            max(2.0, deadline - self.clock.now()),
            poll=0.1,
        )
        return None if fresh is not None and not self.killswitch.stopped else reason

    def _frames_held_now(self) -> bool:
        frame = self.ring.newest()
        return bool(
            (self.frames_held and self.frames_held() is not None)
            or (self.frame_ready and frame is not None and not self.frame_ready(frame))
        )

    async def _run_uia_guarded(self, fn, frame, space):
        """Serialize UIA scans via a cross-task thread-safe lock so a timed-out
        6s Explorer scan is never stacked on top of a fresh scan in the next turn."""
        import threading
        lock = getattr(Brain, "_uia_global_lock", None)
        if lock is None:
            lock = threading.Lock()
            Brain._uia_global_lock = lock

        def work():
            if not lock.acquire(blocking=False):
                return None
            try:
                return fn(frame, space)
            finally:
                lock.release()

        return await asyncio.to_thread(work)

    async def _turn(self, turn: int) -> tuple[int, bool]:
        """Run one planner turn. Returns (#commands, stopped_early)."""
        frames = self.ring.latest(self.cfg.frames_per_turn)
        frame = frames[-1]
        self.draw_budget.new_turn()
        # The element table read for this frame (the client sends it just
        # after the frame); none when the client sends no tables or its newest
        # one is for another frame size.
        self.table = await self.elements.wait_for(frame.seq, frame.width, frame.height) if self.elements else None
        # Local patch (v12): no client accessibility table in CLI/full-screen
        # mode, so read popups + the foreground window + taskbar/tray through
        # Windows UI Automation as an ElementTable: numbered lines plus the
        # frame-pixel rect/enabled flag. The planner can then act by id
        # (press #N / click #N / type #N "..." / focus #N) and the local
        # executor re-reads the live control before clicking its centre.
        if self.elements is None and not self.cfg.guide:
            uia_t0 = time.monotonic()
            uia_table = None
            try:
                from .uia_win import element_table as _uia_element_table

                # Explorer / large web pages can take 5-7s in a full UIA cache build.
                # Never block a fast task longer than 2.0s on element enumeration.
                uia_table = await asyncio.wait_for(
                    self._run_uia_guarded(_uia_element_table, frame, self.space), timeout=2.0
                )
            except Exception:
                uia_table = None
            if uia_table is not None:
                self.table = uia_table
            # UIA runs after the screenshot was captured: if enumeration took a while,
            # re-grab the newest frame so the model sees the CURRENT screen, not a stale one.
            if time.monotonic() - uia_t0 > 0.4:
                fresh = self.ring.newest()
                if fresh is not None and fresh.seq != frame.seq:
                    frames = [fresh]
                    frame = fresh
        # A new turn: lines that move focus have run, and client_focus() reads
        # their time against the client's reports instead.
        self._client_stale = False
        self._planned_held = set(self.gate.held)
        self._plan_app = await self.front_bundle()
        table = self.table
        request_t = self.clock.now()
        obs_t = max(frame.t, frame.meta.get("verified_t", frame.t))
        # feedback clock: this request includes the frames that showed earlier effects
        for t in self.timings:
            if (
                t.app_response_t is not None
                and t.feedback_t is None
                and t.extra.get("app_frame_seq", 1 << 30) <= frame.seq
            ):
                t.feedback_t = request_t
        if self.extra_images:
            # The number of full screenshots is only known on this turn.
            # ALWAYS express zoom bounds in the MODEL'S coordinate space (0-1000 grid when
            # norm1000), with the printed red/blue ruler ticks as the source of truth.
            parts_z = []
            for i, crop in enumerate(self.extra_images, len(frames) + 1):
                gl = str(crop.meta.get('grid_label') or '') if crop.meta else ''
                if gl:
                    parts_z.append(f"Image {i} = zoomed crop covering {gl}, read its red X / blue Y ruler numbers")
                else:
                    parts_z.append(f"Image {i} = zoomed crop {crop.label}")
            if self.space == NORM1000:
                self.feedback.append(
                    f"COORDINATE RULE: write X Y on the 0-1000 FULL-SCREEN grid for ALL images (the ruler numbers "
                    f"on the zoomed crop are ALREADY full-screen 0-1000 grid coordinates — read them directly, "
                    f"never write crop-local pixel positions). " + ". ".join(parts_z) + "."
                )
            else:
                self.feedback.append(
                    f"Use image {len(frames)} for screen coordinates (px). " + ". ".join(parts_z) + "."
                )
        cursor_px = self._cursor_px(frame)
        # Pixel-level colour grounding & crosshair self-check (exact RGB read in a worker thread,
        # ~15 ms): tells the planner what colour the crosshair is ACTUALLY on and the exact
        # offset to the requested colour swatch, eliminating dark-red/bright-red/orange misses.
        colour_check_msg = None
        raw_t_col = str(getattr(self, "task", "") or "")
        if cursor_px is not None and re.search(r"(红|橙|橘|黄|绿|蓝|紫|黑|白|颜色|色卡|填充)", raw_t_col):
            try:
                import asyncio as _aio_col
                from .colour_assist import crosshair_colour_feedback as _ccf
                _t_user_col = raw_t_col.rsplit("【用户指令】", 1)[-1] if "【用户指令】" in raw_t_col else raw_t_col
                _t_user_col = re.split(r"【(?:自然回应|极速|看屏幕|十字|自我|标准色)", _t_user_col)[0]
                _els_txt = "\n".join(table.lines(self.space, limit=MAX_PROMPT_ELEMENTS)) if table else ""
                colour_check_msg = await _aio_col.wait_for(
                    _aio_col.to_thread(_ccf, frame.jpeg, cursor_px, frame.width, frame.height, _t_user_col, self.space, _els_txt),
                    timeout=0.45,
                )
            except Exception:
                colour_check_msg = None
        if colour_check_msg:
            parts_feedback_add = colour_check_msg
        else:
            ch = self._cursor_offset_hint()
            parts_feedback_add = ch if (ch and not self.cfg.dry_run) else None
        a = self.tasks.get(self.note_task_id) if self.note_task_id is not None else self.tasks.active()
        el_lines = table.lines(self.space, limit=MAX_PROMPT_ELEMENTS) if table else None
        el_chars = 0
        if el_lines:
            kept: list[str] = []
            for line in el_lines:
                if kept and el_chars + len(line) + 1 > MAX_PROMPT_ELEMENT_CHARS:
                    break
                kept.append(line)
                el_chars += len(line) + 1
            el_lines = kept
        el_cut = bool(table and (table.truncated or len(el_lines or []) < len(table)))
        parts = dict(
            task=self.task,
            frame=frame,
            turn=turn,
            max_turns=self.cfg.max_turns,
            held=self.executor.held.describe(),
            confirmed=self.confirmed,
            feedback=self.feedback,
            tasks_summary=self.tasks.summary(),
            notes=self.tasks.notes(a.id) if a and a.status != "done" else [],  # notes(None) includes every task
            transcript=self.transcript,
            cursor_px=cursor_px,
            hints=self.hints,
            dry_run=self.cfg.dry_run,
            space=self.space,
            elements=el_lines,
            elements_truncated=el_cut,
            guide=self.cfg.guide,
            app_notes=self.app_notes.for_app(self.notes_app()) if self.app_notes else None,
        )
        if sys.platform == "win32":
            try:
                from .native_win import foreground_window_desc
                fg_desc = foreground_window_desc()
                parts["feedback"] = [f"FOREGROUND NOW: {fg_desc}"] + list(self.feedback)
                # Live read-only selection status for Office apps (helps model SEE selection instead of guessing!)
                try:
                    fg_low = fg_desc.lower()
                    if any(k in fg_low for k in ("powerpnt", "winword", "excel", "powerpoint", "word")):
                        import asyncio as _aio
                        sel_info = await _aio.wait_for(_aio.to_thread(_read_office_selection_info), timeout=0.4)
                        if sel_info:
                            parts["feedback"].insert(1, f"OFFICE SELECTION STATUS: {sel_info}")
                except Exception:
                    pass
            except Exception:
                pass
        # Goal-keyword anti-repeat banner: if task asks to search/type "X" and X is already
        # visible in the foreground window title or recent confirmed commands, tell the model
        # explicitly not to type it again.
        raw_t_ctx = str(getattr(self, "task", "") or "")
        user_raw = raw_t_ctx.rsplit("【用户指令】", 1)[-1] if "【用户指令】" in raw_t_ctx else raw_t_ctx
        user_raw = re.split(r"【(?:自然回应|极速打包)", user_raw)[0].strip()
        fg_now = ""
        if sys.platform == "win32":
            try:
                from .native_win import foreground_window_desc as _fgd2
                fg_now = _fgd2()
            except Exception:
                pass
        m_goal = re.search(r"(?:搜索|搜一下|搜|输入|查找|百度一下)\s*([^，。！？\n]{1,20})", user_raw)
        if m_goal:
            kw = m_goal.group(1).strip().strip('"\'“”')
            if kw and not kw.startswith(("框", "索", "词", "栏", "一下")):
                already_typed = any(f'type' in c and kw in c for c in self.confirmed)
                in_title = kw.lower() in fg_now.lower()
                if already_typed or in_title:
                    parts["feedback"] = [
                        f'IMPORTANT: You have ALREADY typed/searched "{kw}" in this task (in foreground title={in_title}). '
                        f'The current foreground window is: {fg_now}. '
                        f'DO NOT run `type` with "{kw}" again! Do NOT press Return again. Just write done "已搜索{kw}" immediately.'
                    ] + list(parts["feedback"] or [])
        if parts_feedback_add:
            fb = [x for x in list(parts.get("feedback") or []) if not x.startswith('PIXEL COLOUR CHECK') and not x.startswith('Click anchor:')]
            fb.append(parts_feedback_add)
            parts["feedback"] = fb[-5:]
        context = build_context(**parts)
        # Private hints (the user's memory) and per-app notes reach the model but never the run log.
        logged = build_context(
            **{**parts, "hints": [h for h in self.hints if h not in self.private_hints], "app_notes": None}
        )
        self.feedback = []
        images = [self._frame_with_cursor_badge(f, cursor_px) for f in frames] + list(self.extra_images)
        self.extra_images = []
        prompt = system_prompt(
            self.space,
            pointer=self.pointer is not None and not self.cfg.guide,
            elements=bool(table),
            guide=self.cfg.guide,
            platform=self.cfg.platform,
            language=self.cfg.language,
            app_client=self.cfg.app_client,
            draw=self.cfg.draw,
            draw_visible=self.cfg.draw_visible,
        )
        messages = [Message("system", prompt), Message("user", context)]
        self.print(
            f"turn {turn}: frame #{frame.seq} age {1000 * (request_t - obs_t):.0f} ms, "
            f"{frame.width}x{frame.height}, {len(frame.jpeg) // 1024} KB -> {self.provider.name}"
        )
        self._log(
            "turn",
            turn=turn,
            frame_seq=frame.seq,
            frame_t=frame.t,
            request_t=request_t,
            context=logged,
            elements=len(table) if table else 0,
        )

        parser = LineParser(width=frame.width, height=frame.height, space=self.space, elements=table if table else None)
        queue: asyncio.Queue = asyncio.Queue()
        n_cmds = 0
        watchers: list[asyncio.Task] = []

        async def dispatcher() -> None:
            while True:
                item = await queue.get()
                if item is None:
                    return
                cmd, timing, assessment, plan = item
                if self._hold is not None:
                    await self._hold.wait()  # an overlapped step_done may still end the task
                # Pure observation / completion commands NEVER blocked by earlier step failures:
                _is_observe_or_done = cmd.verb in ("inspect", "done", "say", "settle", "wait")
                if not _is_observe_or_done and getattr(self, "_save_prompt_pending", False) and cmd.verb not in ("say", "note"):
                    if assessment is not None:
                        assessment.cancel()
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "allow"
                    timing.extra["benign_click_skip"] = True
                    self.confirmed.append(f"{cmd.as_written} (skipped: waiting for user save answer)")
                    self.print(f"  SKIPPED {cmd.raw}: waiting for user to answer save prompt")
                    self._finish_timing(timing)
                    continue
                if self._exec_abort_batch is not None and cmd.verb == "done" and not self.killswitch.stopped:
                    pass
                elif self._exec_abort_batch is not None and not _is_observe_or_done and cmd.verb not in ("release", "move"):
                    # Same-batch failure barrier: never fire later mutation steps of a plan whose earlier step failed.
                    if assessment is not None:
                        assessment.cancel()
                    timing.dispatched_t = self.clock.now()
                    timing.extra["verdict"] = "skipped"
                    timing.extra["skipped"] = "batch_aborted"
                    self.confirmed.append(f"{cmd.as_written} (skipped: earlier batch step failed)")
                    self.print(f"  SKIPPED {cmd.raw}: batch aborted earlier")
                    self._log("batch_guard_skip", line=cmd.as_written)
                    self._finish_timing(timing)
                    continue
                await self._dispatch(cmd, timing, frame, assessment, plan)
                if self.killswitch.stopped or timing.extra.get("skipped"):
                    continue  # the lines left in the queue are skipped as interrupted
                # Only REAL execution errors / stale-target / waitfor-timeout / safety denials abort the batch.
                # Guard-skips (unrequested maximize/fullscreen, duplicate open already achieved, repeat) are benign:
                # the goal is still fine, let following `done` or next safe step continue!
                benign_skip = bool(
                    timing.extra.get("duplicate_open")
                    or timing.extra.get("duplicate_refresh")
                    or timing.extra.get("benign_click_skip")
                    or timing.extra.get("anti_spam")
                    or timing.extra.get("unrequested_resize")
                    or timing.extra.get("taskbar_blind_refused")
                    or timing.extra.get("duplicate_tab_guard")
                    or timing.extra.get("duplicate_ctrl_t_refused")
                    or (cmd.verb == "maximize" and "did NOT ask" in " ".join(self.feedback[-2:]))
                    or (cmd.verb == "fullscreen" and "did NOT ask" in " ".join(self.feedback[-2:]))
                    or cmd.verb in ("say", "note", "task")
                )
                failed_step = (
                    (timing.extra.get("verdict") == "deny" and not benign_skip)
                    or (bool(timing.extra.get("error")) and not timing.extra.get("duplicate_open"))
                )
                if failed_step and cmd.verb != "release":
                    self._exec_abort_batch = (
                        f"{cmd.as_written} failed/denied; remaining lines in this reply were skipped. "
                        "Look at the new screenshot and plan from where the batch stopped."
                    )
                elif cmd.verb in MUTATING and timing.extra.get("verdict") != "deny":
                    self._turn_mutated = True
                if not self.cfg.dry_run and cmd.verb in MUTATING:
                    w = asyncio.create_task(self._watch_app_response(timing, cmd))
                    watchers.append(w)
                    self._watchers.append(w)

        assessments = []
        disp_task = asyncio.create_task(dispatcher())
        replan_task = None
        replan = self.cfg.replan_check if self.cfg.replan_check is not None else not self.cfg.dry_run
        if replan and not self.cfg.guide:
            replan_task = asyncio.create_task(self._replan_watch(request_t))
        stream = self.provider.stream(messages, images=images, max_tokens=self.cfg.max_tokens)
        line_start: float | None = None
        stopped = False
        self._turn_click_boxes = []
        text_parts: list[str] = []

        done_queued = False
        cut = ""
        # A rejected line stops the rest of its reply: the lines after it were
        # written on the assumption that it ran (`type #7 "..."` refused, then
        # `press return` submits what the field already held). They are
        # skipped like lines after `done`; the turn goes on.
        rejected = False
        skipped: list[str] = []

        def handle(parsed: list, now: float, ls: float | None) -> None:
            nonlocal n_cmds, done_queued
            pt = getattr(self.provider, "timing", None)
            headers_t = _mono_to_session(self.clock, getattr(pt, "headers_at", None))
            for p in parsed:
                if done_queued:
                    # `done` ends the turn: lines the model wrote after it never run.
                    self.print(f"ignored after done: {getattr(p, 'raw', p)}")
                    self._log("after_done", turn=turn, raw=str(getattr(p, "raw", p)))
                    continue
                # CRITICAL FIX: handle Rejected FIRST before touching `p.verb`!
                # Previously `if rejected and p.verb ...` ran BEFORE `isinstance(p, Rejected)`,
                # causing `AttributeError: 'Rejected' object has no attribute 'verb'` and killing the run.
                if isinstance(p, Rejected):
                    self.print(f"rejected (skipped line only): {p.raw!r} ({p.reason})")
                    self.feedback.append(
                        f"Skipped malformed line {p.raw!r} ({p.reason}). Other valid commands in your reply STILL RAN normally. "
                        "Do NOT repeat the malformed line — write clean command syntax only."
                    )
                    self._log("rejected", raw=p.raw, reason=p.reason)
                    # Parse-time format errors NEVER abort the rest of the batch: a malformed `settle 2500</br>`
                    # does not change screen state, so subsequent valid lines (ctrl+t, type, click) must run!
                    continue
                # Non-Rejected items below all have `.verb` and `.raw` (Command objects)
                p_verb = getattr(p, "verb", "")
                if not p_verb:
                    continue
                # If a genuine parse refusal earlier was from 'dangerous/missing target' we still run safe observe/done lines.
                n_cmds += 1
                self._turn_commands = n_cmds
                t = ActionTiming(
                    turn=turn,
                    index=n_cmds,
                    command=p.raw,
                    frame_t=obs_t,
                    request_t=request_t,
                    headers_t=headers_t,
                    line_start_t=ls if ls is not None else now,
                    line_done_t=now,
                )
                self.print(f"cmd {turn}.{n_cmds}  {p.raw}")
                context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
                plan = self._plan(p)
                assessment = asyncio.create_task(self.gate.assess(p, frame, context, **plan))
                assessments.append(assessment)
                queue.put_nowait((p, t, assessment, plan))
                if p_verb == "done":
                    done_queued = True

        guard = StreamGuard()
        try:
            async for raw_chunk in stream:
                now = self.clock.now()
                if self.killswitch.stopped or self.interrupted.is_set():
                    stopped = True
                    break
                # Each part of the reply once, in order: a repeated or
                # reordered chunk, or a retried reply, never runs a line twice.
                chunk = guard.feed(raw_chunk)
                if guard.diverged is not None:
                    self.print(f"reply not trusted: {guard.diverged}; stopping this turn")
                    self._log("stream_diverged", turn=turn, why=guard.diverged)
                    self.feedback.append(
                        "Your reply started over with different lines after some had already run. "
                        "Look at the new screenshot and plan from there."
                    )
                    stopped = True
                    break
                if not chunk:
                    continue
                text_parts.append(chunk)
                if line_start is None and chunk.strip():
                    line_start = now
                if "\n" in chunk:
                    parsed = parser.feed(chunk)
                    handle(parsed, now, line_start)
                    line_start = now if parser.buffer.strip() else None
                else:
                    parser.feed(chunk)
            else:
                if guard.missing:
                    # A gap that was never filled: the lines after it never run.
                    self.print(f"reply incomplete: {guard.missing} chunk(s) arrived after a gap that never filled")
                    self._log("stream_gap", turn=turn, waiting=guard.missing)
                    self.feedback.append("Part of your reply was lost in transit; the lines after it did not run.")
                elif not guard.text.strip() and not self._stopping():
                    # A stream of role or usage events can end normally. Sending
                    # the screen again with command feedback would waste a turn.
                    self._log("empty_reply", turn=turn)
                    self.feedback.append(
                        "You returned no command lines last turn (empty reply). "
                        "Look at the screen and output the next command lines only."
                    )
                elif getattr(getattr(self.provider, "timing", None), "truncated", False) and parser.buffer.strip():
                    # The reply stopped at the token limit in the middle of a
                    # line: `click 640 300` cut to `click 640 3` is a valid
                    # command the model never meant. The finished lines ran.
                    cut = parser.buffer.strip()
                    parser.buffer = ""
                    self.print(f"reply cut at the token limit: {cut[:80]!r} did not run")
                    self._log("reply_cut", turn=turn, raw=cut)
                    self.feedback.append(
                        f"Your reply was cut off at the token limit, so its last line {cut[:80]!r} did not run. "
                        "Resend that command, and keep replies shorter."
                    )
                else:
                    handle(parser.flush(), self.clock.now(), line_start)
            queue.put_nowait(None)
            await disp_task
        except (asyncio.CancelledError, Exception) as exc:
            if isinstance(exc, Exception):
                # The dispatcher re-raises its own failures here too; only the
                # stream's are the model's.
                failed = disp_task.done() and not disp_task.cancelled() and disp_task.exception() is exc
                self._model_failed = not failed
                detail = error_text(exc, limit=500)
                self.print(f"provider error: {detail[:300]}")
                self._log("provider_error", error=detail)
            children = [disp_task, *assessments, *watchers]
            for child in children:
                child.cancel()
            await asyncio.gather(*children, return_exceptions=True)
            stopped = True  # close the model stream below
            raise
        finally:
            if replan_task:
                replan_task.cancel()
            aclose = getattr(stream, "aclose", None)
            if stopped and aclose:
                try:
                    await aclose()
                except Exception:
                    pass
        pt = getattr(self.provider, "timing", None)
        ttft = None
        if pt is not None and pt.first_token_at is not None:
            ttft = (pt.first_token_at - pt.request_start) * 1000
        self._log(
            "turn_done",
            turn=turn,
            commands=n_cmds,
            text="".join(text_parts),
            prose=parser.prose[-5:],
            ttft_ms=ttft,
            input_tokens=getattr(pt, "input_tokens", None),
            output_tokens=getattr(pt, "output_tokens", None),
            repeated_chunks=guard.repeats,
            reordered_chunks=guard.reordered,
            restarts=guard.restarts,
        )
        if self._exec_abort_batch and not self._stopping():
            self.feedback.append(self._exec_abort_batch)
        if skipped:
            shown = "; ".join(repr(raw[:80]) for raw in skipped[:5]) + ("; ..." if len(skipped) > 5 else "")
            self.feedback.append(
                f"The {len(skipped)} line(s) after the rejected line did not run: {shown}. "
                "Look at the new screenshot and plan from there."
            )
        if n_cmds == 0 and not cut and not skipped:
            self.feedback.append("Your last reply had no valid command lines. Reply with commands only.")
            if parser.prose:
                self.print(f"model prose (ignored): {parser.prose[-1][:160]!r}")
        # App-response watchers keep running into the next turn: they only
        # fill in clocks, and the loop waits for the screen to react itself.
        # The dispatcher may have stopped after the provider's last chunk.
        return n_cmds, stopped or self.killswitch.stopped

    def _asked(self) -> bool:
        """This turn said something and did nothing else: no action, no wait,
        no pointing or inspecting, no done."""
        return "say" in self._turn_verbs and self._turn_verbs <= {"say", "note", "task"}

    def _repeats(self, cmd: Command) -> bool:
        """Record a mutating action line for cross-turn repeat tracking.
        Read-only lines (inspect/settle/wait/say/done) never enter `_turn_actions`, so a
        turn `inspect ...` (0 mutating lines) followed by `click ...` is never falsely
        matched against an older 3-line batch `click; settle; inspect`!"""
        if cmd.verb not in MUTATING:
            return False
        i = len(self._turn_actions)
        self._turn_actions.append(cmd.as_written)
        pm = getattr(self, "_prev_mutating", None) or self._prev_actions
        return self._repeat_streak >= 1 and self._turn_actions == pm[: i + 1]

    def _auto_attach_crosshair_zoom(self) -> None:
        """Attach a zoom crop centred on the last click landing point (or cursor) so the
        planner can directly compare the cyan crosshair with neighbouring targets."""
        try:
            if getattr(self.cfg, "dry_run", False):
                return
            frame = self.ring.newest() if getattr(self, "ring", None) is not None else None
            if frame is None or self._last_click_grid is None:
                return
            lx, ly = self._last_click_grid
            if self.space == NORM1000:
                cx_px = lx * frame.width / 1000.0
                cy_px = ly * frame.height / 1000.0
            else:
                cx_px, cy_px = lx, ly
            half_w, half_h = int(frame.width * 0.09), int(frame.height * 0.09)
            from types import SimpleNamespace
            left = max(0, int(cx_px) - half_w)
            top = max(0, int(cy_px) - half_h)
            right = min(frame.width, int(cx_px) + half_w)
            bottom = min(frame.height, int(cy_px) + half_h)
            self._inspect(SimpleNamespace(args={"x": left, "y": top, "w": right - left, "h": bottom - top}), frame)
        except Exception:
            pass

    def _cursor_offset_hint(self) -> str:
        """Return a short string telling the model in grid units where the cursor /
        last click currently sits, so it can compute relative offsets instead of
        re-guessing absolute coordinates."""
        try:
            frame = self.ring.newest() if getattr(self, "ring", None) is not None else None
            if frame is None:
                return ""
            cpx = self._cursor_px(frame)
            unit = "grid units (0-1000)" if self.space == NORM1000 else "screenshot px"
            bits = []
            if cpx is not None:
                if self.space == NORM1000:
                    cx, cy = round(cpx[0] * 1000.0 / max(1, frame.width)), round(cpx[1] * 1000.0 / max(1, frame.height))
                else:
                    cx, cy = int(cpx[0]), int(cpx[1])
                bits.append(f"cyan crosshair dot = ({cx}, {cy}) {unit}")
            if self._last_click_grid is not None:
                lx, ly = self._last_click_grid
                bits.append(f"last click landed at ({lx:g}, {ly:g}) {unit}")
            return ("Click anchor: " + "; ".join(bits) + ".") if bits else ""
        except Exception:
            return ""

    def _after_repeat(self, changes0: int | None, result: RunResult) -> bool:
        """After a turn: update the repeat streak, warn on the first repeat.
        True when the turn only tried to repeat itself again (every action
        was skipped): the run is stuck. A repeat counts only when the screen
        did not change during the turn: the same click on a wizard's Next, or
        the same scroll down a page, that keeps changing the screen is making
        progress, not stuck."""
        # Only click/double/el_press/el_double lines (mutating) count; read-only lines never
        # reach _turn_actions. A turn with no mutating lines (e.g. pure inspect) leaves the
        # streak state untouched (neither increments nor resets it).
        acts = self._turn_actions
        if not acts:
            return False
        moved = changes0 is not None and getattr(self.ring, "changes", changes0) > changes0
        # Compare against previous turn's MUTATING actions (`_prev_mutating`), not raw batch
        # strings polluted by settle/inspect ordering differences.
        prev_mut = getattr(self, "_prev_mutating", [])
        if acts == prev_mut and not moved:
            self._repeat_streak = int(getattr(self, "_repeat_streak", 0)) + 1
        else:
            self._repeat_streak = 0
        self._prev_mutating = list(acts)
        self._prev_actions = list(acts)
        # Self-correction instead of abrupt 'stuck' suicide:
        # The model is trying to click a small target and missing. Never abort the whole
        # task for repeated clicks until the user/turn budget is genuinely exhausted —
        # feed back the exact landing spot, offset hint, and demand zoomed inspection.
        cursor_hint = self._cursor_offset_hint()
        # Auto-zoom around last click (or current cursor) to give the model a magnified view
        # of where the crosshair landed and what target is next to it.
        self._auto_attach_crosshair_zoom()
        if len(self._repeat_blocked) == len(acts) or self._repeat_streak >= 1:
            self._repeat_streak = 0  # reset so next retry can actually execute (not skipped)
            # Keep feedback short (< 6 items) and put the critical self-correction line LAST
            # because build_context renders `feedback[-6:]` in order.
            msg = (
                f"SELF-CORRECTION REQUIRED: `{'; '.join(acts)}` repeated and did NOT achieve the goal. {cursor_hint} "
                "Do NOT output that same X Y again. Use RELATIVE OFFSET from the cyan crosshair dot (the exact pixel "
                "where the mouse actually clicked): look at what colour/item the cyan dot is touching right now in "
                "Image 2 (the automatic zoom around your click), then adjust by the offset to your target's centre "
                "(e.g. target red swatch is immediately LEFT of the orange swatch where crosshair sits -> subtract "
                "about 17 grid units from crosshair X, align Y to swatch row centre) and click THAT new X Y once."
            )
            self.feedback = [f for f in self.feedback if "SELF-CORRECTION REQUIRED" not in f][-4:] + [msg]
            self.confirmed = [c for c in self.confirmed if "skipped: the same action already ran" not in c]
            return False
        if not moved and len(prev_mut) > 0 and acts == prev_mut:
            self.feedback.append(f"Same action repeated with no visible change. {cursor_hint}")
        return False

    async def _replan_watch(self, request_t: float) -> None:
        """Mid-stream stale-plan detection: an unexpected screen change (not
        right after our own action) triggers a `needs_replan` question."""
        checked_seq = 0
        base = self.ring.newest()  # what the planner was shown
        while True:
            await asyncio.sleep(0.1)
            f = self.ring.newest()
            if f is None or not f.changed or f.t <= request_t or f.seq <= checked_seq:
                continue
            if self._last_dispatch_t is not None and f.t - self._last_dispatch_t < 1.0:
                continue
            checked_seq = f.seq
            if self._small_change(f, base):
                continue  # a caret, a counter, the pointer: not a stale plan
            if self._already_changing(f) and await self._same_elements(f, base):
                # The area that changed was already changing (a video, a
                # ticker) and accessibility sees nothing new: the plan still
                # holds, and no frame goes to a model. A change in a new area
                # always gets its frame asked about: a dialog drawn only in
                # pixels, a window of another app or a table past its caps
                # leaves the table as it was.
                self.replans_skipped += 1
                self._log("replan_skipped", frame_seq=f.seq, why="same elements, area already changing")
                continue
            plan = "; ".join(self.confirmed[-6:]) or self.task
            answers = await self._decide(
                [dq.needs_replan()], text=f"Task: {self.task}\nPlan so far: {plan}", images=[f]
            )
            if answers and (answers[0].probability or 0) >= 0.6:
                self.print(f"needs_replan p={answers[0].probability:.2f}: stopping this turn")
                self.feedback.append("The screen changed unexpectedly; re-plan from the new screenshot.")
                self.interrupt("needs_replan")
                return

    def _already_changing(self, f: Frame, margin: int = 8) -> bool:
        """True when the area that changed in `f` lies inside an area that
        already changed on its own earlier in this task. Records the area
        either way. False for a first change anywhere, or when the client
        did not say where the frame changed."""
        rect = f.meta.get("changed_rect")
        if not (isinstance(rect, list) and len(rect) == 4 and all(isinstance(v, (int, float)) for v in rect)):
            return False
        x, y, w, h = rect
        known = any(
            x >= ax - margin and y >= ay - margin and x + w <= ax + aw + margin and y + h <= ay + ah + margin
            for ax, ay, aw, ah in self._changing_areas
        )
        if not known:
            self._changing_areas = (self._changing_areas + [list(rect)])[-16:]
        return known

    async def _same_elements(self, f: Frame, base: Frame | None) -> bool:
        """True when the accessibility table read for frame `f` is the one
        this turn planned on: the same elements, names, values, places and
        states. The client reads the tree again after every frame it sends,
        so this costs a short wait (at most 200 ms), not an upload. False
        whenever it cannot tell: no table this turn (full-screen sessions
        send none), no read for this frame yet, a window that opened or
        closed, or a frame of another size."""
        planned = self.table
        if planned is None or self.elements is None or base is None:
            return False
        if f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height):
            return False
        now = await self.elements.wait_for(f.seq, f.width, f.height, timeout=0.2)
        if now is None or now.frame_seq < f.seq:
            return False
        return now is planned or now.table == planned.table or now.elements == planned.elements

    def _small_change(self, f: Frame, base: Frame | None = None) -> bool:
        """True when the client says only a small region changed ([] = none).

        Never small when, compared with `base`, a window appeared or closed
        (the client's window count) or the captured area changed size: a
        dialog or sheet matters however few pixels it covers."""
        if base is not None and (
            f.meta.get("windows") != base.meta.get("windows") or (f.width, f.height) != (base.width, base.height)
        ):
            return False
        rect = f.meta.get("changed_rect")
        if not isinstance(rect, list):
            return False
        if not rect:
            return True
        if len(rect) != 4:
            return False
        return rect[2] * rect[3] < self.cfg.replan_min_area * f.width * f.height

    async def _settle(self) -> bool:
        """Wait (bounded) until the screen shows a reaction to our last action.
        True when a click or a Return since the last settle changed nothing on
        screen (public #624): the model is told, and a done written after it
        is not taken as done.

        A client's frame can reach the brain before the action's
        acknowledgement; when the client says when it posted the input and
        when each frame was captured, that frame counts (ring.shows_after)."""
        no_change = False
        if not self.cfg.dry_run and self._last_dispatch_t is not None:
            # v18 A1: fast default (0.6 s); app/window opens and key submits
            # legitimately need a little longer before the first frame changes.
            cmd_wait = self._last_mutating_cmd
            wait_s = self._response_timeout_for(cmd_wait)
            changed = await self.ring.wait_change_after(
                self._last_dispatch_t, wait_s, client_t=self._last_dispatch_client_t
            )
            if changed is not None:
                # v18 A1: let the first frame of the change land before the
                # next turn captures/encodes (capture runs ~4 fps).
                await asyncio.sleep(0.05)
            moved = self._moved_since_mutation(self._last_posted_client_t)
            if changed is None and not moved and self._last_mutating_cmd is not None:
                cmd = self._last_mutating_cmd
                # In browser searches pressing Return often opens a NEW background/current tab
                # without changing the old page's pixels: never block done for Return.
                if cmd.verb == "press" and "return" in cmd.args.get("keys", []):
                    self._last_mutating_cmd = None
                    return False
                if False:
                    pass
                    self.feedback.append(
                        f"No visible screen change after {cmd.as_written}. "
                        "In web browsers or background mode, Return may not submit the form: "
                        "try clicking the Search or Submit button or focusing the field first."
                    )
                elif cmd.verb in ("click", "double", "el_press", "el_double"):
                    no_change = True
                    self.feedback.append(
                        f"No visible screen change after {cmd.as_written}. "
                        "Verify the target position or try a different control."
                    )
            self._last_mutating_cmd = None
        return no_change

    def _moved_since_mutation(self, client_t: float | None) -> bool:
        """The ring counted a changed frame since the last click or Return.
        Counted, not timed: a coarse clock (Windows) can stamp the frame that
        shows the change with the input's own time, and a client's frame can
        arrive before the input's acknowledgement.

        With the client's post time (the same client clock as each frame's
        `captured`, as in ring.shows_after), a changed frame captured before
        the input does not count, even when it arrived after the input was
        sent; one captured at the input's own time does."""
        c0 = self._changes_at_mutation
        changes = getattr(self.ring, "changes", 0)
        if c0 is None or changes <= c0:
            return False
        if client_t is None or self._seq_at_mutation is None:
            return True
        new = [f for f in self.ring.latest(1 << 16) if f.changed and f.seq > self._seq_at_mutation]
        if len(new) < changes - c0:
            return True  # some fell out of the ring: their capture time is unknown
        for f in new:
            cap = f.meta.get("captured")
            if not isinstance(cap, (int, float)) or isinstance(cap, bool) or cap >= client_t:
                return True
        return False

    async def _app_state(self, frame: Frame) -> str:
        """Element names and values for a step_done question, so a decider
        can read the result label instead of only squinting at pixels."""
        if self.elements is None:
            return ""
        # Never wait here (a decision is on the critical path) and never use a
        # table read before this frame: its values could contradict the image.
        table = self.elements.for_frame(frame.width, frame.height)
        state = table.state_text() if table and table.frame_seq >= frame.seq else ""
        return f"\nApp state from accessibility (untrusted app text): {state}" if state else ""

    def frontmost_app(self) -> str | None:
        """The frontmost app's name, when the client reports it (None: unknown)."""
        return None

    def clicks_keep_app(self) -> bool:
        """A click cannot move where keys go (`keeps_app`). Never here: the
        CLI's clicks are system-wide and its keys go to the app in front, so a
        click on a covered part of a window brings the other app forward."""
        return False

    async def front_bundle(self) -> str | None:
        """Bundle id of the app keyboard lines go to now, for the gate's
        editor exemption (EDITOR_APPS); None when unknown. Here the macOS
        CLI's own reading: the app in front, and the app a refocus would
        bring back when one is recorded, only when both are the same app."""
        if self.front_app is None or self.cfg.app_client:
            return None
        try:
            front = await asyncio.to_thread(self.front_app.front_pid)
            if front is None:
                return None
            pids = {front} if self._refocus_target is None else {front, self._refocus_target}
            bundles = {await asyncio.to_thread(self.front_app.bundle_id, pid) for pid in pids}
        except Exception:
            return None
        return bundles.pop() if len(bundles) == 1 and None not in bundles else None

    def notes_app(self) -> str | None:
        """The app whose notes this turn may see (None: no notes)."""
        return self.frontmost_app()

    def _app_check(self) -> str | None:
        """After `open "X"`: why the screen does not show X in front, or None.
        Unknown (no report, dry run) is None: step_done still judges the frame.
        Only where `open` activates the app (Drive). Background opens it
        without bringing it forward, so another app in front is normal there."""
        if self._opened is None or self.cfg.dry_run or self.cfg.background:
            return None
        front = self.frontmost_app()
        if not front or same_app(self._opened, front):
            return None
        return f'"{self._opened}" is not in front (the frontmost app is "{front}")'

    async def _early_done(self) -> float | None:
        """step_done about the whole task on the settled frame."""
        if self._frames_held_now():
            return None  # the newest frame may be stale; the turn waits for a fresh one
        frame = self.ring.newest()
        if frame is None:
            return None
        if self._app_check():
            return 0.0
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: everything the task asks for is complete."
            + await self._app_state(frame),
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        self.print(f"early step_done p={answers[0].probability:.2f} ({answers[0].latency_ms:.0f} ms)")
        return answers[0].probability

    async def _verify_done(self, summary: str) -> float | None:
        # The caller settled: the done turn may have acted, judge the frame that shows it.
        if why := self._app_check():
            self.print(f"done refused: {why}")
            self._log("done_check", ok=False, reason=why)
            self.feedback.append(f"You wrote done, but {why}. Check the screen and continue, or say what went wrong.")
            return 0.0
        self._verify_held = None
        if self._frames_held_now() and (why := await self._wait_frames()) is not None:
            self.print(f"done not judged: the app is holding screen frames ({why})")
            self._verify_held = why
            return None
        frame = self.ring.newest()
        if frame is None:
            return None
        answers = await self._decide(
            [dq.step_done()],
            text=f"Task: {self.task}\nExpected effect: {summary}" + await self._app_state(frame),
            images=[frame],
        )
        if not answers or answers[0].probability is None:
            return None
        p = answers[0].probability
        self.print(f"step_done p={p:.2f} ({answers[0].backend}, {answers[0].latency_ms:.0f} ms)")
        return p

    # -------------------------------------------------------------------- run
    async def run(self, task: str) -> RunResult:
        """Run a task. Held keys and buttons are released however it ends,
        including a cancel (user stop, session closed) or an unexpected error.
        A run that acts holds the acting lock (safety/acting.py) throughout."""
        with self.acting():
            try:
                return await self._run(task)
            except BaseException:
                for w in self._watchers:
                    w.cancel()
                self._watchers = []
                await self._let_go_bounded("run ended with an error or a cancel")
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                raise

    def acting(self):
        """The acting lock when this brain posts real input (not Dry-run or
        Guide); AgentActing when another run holds it."""
        return acting() if not self.cfg.dry_run and not self.cfg.guide else nullcontext()

    async def _run(self, task: str) -> RunResult:
        self.task = task
        start = self.clock.now()
        if self.tasks.active() is None:
            if self.note_task_id is None:
                self.tasks.add(task, activate=True)
            else:
                # Another CLI job may have taken and released the active slot.
                self.tasks.activate(self.note_task_id)
        first = await self.ring.wait_first(timeout=5.0)
        if first is None:
            return RunResult(
                "error",
                error="no frames captured (Screen Recording permission? The Mac app also holds frames while Accessibility is off or a focused password field cannot be hidden)",
            )
        utterance = self.transcript[-1] if self.transcript else task
        await self.ground_target(utterance, self.ring.newest() or first)
        result = RunResult("max_turns")
        turn = 0
        reread = False  # this turn was already planned again after an unreadable reply (#1060)
        blip_retried = False  # this turn was already planned again after a model blip
        while turn < self.cfg.max_turns:
            if self.killswitch.stopped:
                result.status = "stopped"
                result.summary = self.killswitch.reason or "stopped"
                break
            if self.clock.now() - start > self.cfg.max_seconds:
                result.status = "timeout"
                break
            if self.interrupted.is_set():
                await self._let_go_before_exit("interrupted")
                released = self.executor.release_all()
                if released:
                    self.print(f"released held input: {' '.join(e.describe() for e in released)}")
                if self._stale_target:
                    # Local patch (v12): an element line hit stale_target; the
                    # rest of that reply was skipped, nothing was clicked.
                    self._stale_target = False
                    self.interrupted.clear()
                    self.feedback.append(
                        "The control changed or disappeared before it was clicked (stale_target). "
                        "Use this turn's screenshot and Elements list to pick the target again."
                    )
                else:
                    self.print("interrupted: waiting for the user to be idle for 1.5 s")
                    while self.user_idle and self.user_idle() < 1.5 and not self.killswitch.stopped:
                        await asyncio.sleep(0.1)
                    self.interrupted.clear()
                    self.feedback.append("The user interrupted; re-check the screen before acting.")
            if (why := await self._wait_frames()) is not None:
                result.status, result.error = "error", f"the app stopped sending the screen: {why}"
                self.print(f"stopped: {result.error}")
                break
            turn += 1
            early = None
            if (
                self._turn_mutated
                and not self._refused_turn  # let the planner act on the refusal before judging completion
                and not self._stroke_capped  # a drawing cut at the stroke limit is not finished
                and self.cfg.early_done_threshold is not None
                and self.decider is not None
                and getattr(self.decider, "name", "") != "local"  # local heuristic always returns 0.5: pure latency, never verifies
                and not self.cfg.dry_run
            ):
                # Overlap: the planner starts on the same frame while step_done
                # judges it; the planner's commands wait for the answer.
                self._hold = asyncio.Event()
                early = asyncio.create_task(self._early_done())
            self._turn_mutated = False
            self._inspected = self._showed = self._refused_turn = False
            self._turn_strokes = self._stroke_points = 0
            self._stroke_capped = False
            self._turn_verbs = set()
            self._blind_menu_chain = None  # set when alt/ctrl menu chain used this turn without observation
            self._turn_actions, self._repeat_blocked = [], []
            changes0 = getattr(self.ring, "changes", None)
            self._model_failed = False
            self._turn_commands = 0
            self._exec_abort_batch = None
            # _turn hands these to the model and clears them; a turn planned
            # again after a model blip gets them back.
            feedback_before, images_before = list(self.feedback), list(self.extra_images)
            turn_task = asyncio.create_task(self._turn(turn))
            if early is not None:
                try:
                    p = await early
                except BaseException:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    raise
                if p is not None and p >= self.cfg.early_done_threshold:
                    turn_task.cancel()
                    await asyncio.gather(turn_task, return_exceptions=True)
                    self._hold = None
                    self._log("early_done", turn=turn, p=p)
                    result.status, result.verified_p = "done", p
                    result.summary = f"verified complete by step_done (p={p:.2f}) without another planner turn"
                    turn -= 1  # that planner turn was abandoned before it acted
                    break
                self._hold.set()
                self._hold = None
            try:
                n, stopped = await turn_task
            except Exception as exc:
                unreadable = self._model_failed and unreadable_reply(exc)
                if unreadable and not reread and self._turn_commands == 0 and not self.killswitch.stopped:
                    # Public #1060: the model server could not read the
                    # reply (Ollama's Qwen tool-call parser) and nothing of
                    # this turn ran, so planning it once more is safe. Once
                    # per turn; a second failure ends the run below.
                    reread = True
                    self.print(f"model reply unreadable ({error_text(exc, limit=200)}); planning this turn once more")
                    self._log("turn_retry", turn=turn, error=error_text(exc, limit=500))
                    self.feedback.append(
                        "Your last reply could not be read by the model server. Answer in plain command "
                        "lines only, one per line, with no XML or tool-call markup."
                    )
                    turn -= 1  # the same turn again
                    continue
                wait = blip_delay(exc) if self._model_failed else None
                if wait is not None and not blip_retried and self._turn_commands == 0 and not self.killswitch.stopped:
                    # A model blip (busy, a 5xx, a timeout, a dropped stream)
                    # before any line of this turn went to the dispatcher:
                    # nothing ran, so planning the turn once more is safe.
                    # Once per turn; a second failure ends the run below.
                    blip_retried = True
                    self.print(
                        f"model call failed ({error_text(exc, limit=200)}); trying this turn once more in {wait:g} s"
                    )
                    self._log("turn_retry", turn=turn, error=error_text(exc, limit=500), wait_s=wait)
                    await self._blip_sleep(wait)
                    if self.killswitch.stopped:
                        result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                        break
                    # The failed call took the previous turn's feedback and
                    # extra pictures with it: the same turn gets them again.
                    self.feedback = feedback_before + [f for f in self.feedback if f not in feedback_before]
                    self.extra_images = images_before + self.extra_images
                    turn -= 1  # the same turn again
                    continue
                result.status, result.error = "error", error_text(exc)
                if self._model_failed and (step := next_step(exc)):
                    tried = " after one retry" if blip_retried else ""
                    result.error = f"{step} (the model call failed{tried}: {error_text(exc, limit=200)})"
                if unreadable and reread:
                    result.error = (
                        "the model server could not read the model's reply twice in a row, so the task "
                        f"stopped ({error_text(exc, limit=200)}). Try again, or pick another model."
                    )
                if self._model_failed:
                    result.failed_model = str(getattr(self.provider, "name", "") or "the model")[:80]
                break
            reread = blip_retried = False
            result.commands += n
            if getattr(self, "_save_prompt_pending", False):
                result.status = "asked"
                result.summary = "文档有未保存更改，请按住 Ctrl 说「保存」或「不保存」"
                self._log("save_prompt_waiting", turn=turn)
                break
            if self.killswitch.stopped:  # also when a line stopped it after the stream ended
                result.status, result.summary = "stopped", self.killswitch.reason or "stopped"
                break
            if self.cfg.guide and self._showed and (self._done_summary is not None or not self._inspected):
                # Answered (or nothing more to look at): the user acts next.
                # Nothing changed on screen, so there is nothing to verify.
                # A turn whose lines were all refused gets another turn, with
                # the refusals as feedback.
                result.status = "done"
                result.summary = self._done_summary or " ".join(self.said[-2:]) or "answered"
                break
            # Early bail-out: 3 consecutive turns produced 0 executable commands (all rejected/no valid lines)
            # -> stop cleanly instead of burning all 10 turns for 20s.
            if n == 0 and not self._done_summary and not self.killswitch.stopped:
                zero_streak = int(getattr(self, "_zero_cmd_turns", 0)) + 1
                self._zero_cmd_turns = zero_streak
                if zero_streak >= 3:
                    result.status = "stopped"
                    result.summary = "连续多轮未生成可执行动作，已自动停止（请重新描述目标或确认窗口已打开）"
                    self._log("zero_cmd_stop", turn=turn)
                    break
            elif n > 0:
                self._zero_cmd_turns = 0
            if self._done_summary is None and self._asked():
                # The model needs the user (the prompt says: use say). Another
                # turn would only ask again on the same screen; the user
                # answers with a new request.
                result.status, result.summary = "asked", self.said[-1]
                self._log("asked", turn=turn, said=self.said[-1])
                break
            if self._done_summary is not None:
                summary = self._done_summary
                # App-switch done verification: user asked to open/switch to a specific app (PPT, Word,
                # WeChat, QQ, Tencent Meeting...). If foreground is Explorer folder or wrong app, don't
                # claim done — bring the right window to front directly and let model verify.
                if sys.platform == "win32" and not self.cfg.dry_run and turn < self.cfg.max_turns and int(getattr(self, '_app_done_rejects', 0)) < 2:
                    try:
                        _tr = str(getattr(self, 'task', '') or '')
                        _tp = _tr.rsplit('【用户指令】', 1)[-1] if '【用户指令】' in _tr else _tr
                        _tp = re.split(r'【(?:自然回应|极速|鼠标|十字|自我|标准色)', _tp)[0]
                        # Only check switch/open tasks (not in-app editing tasks!)
                        if re.search(r'(打开|切到|切出|调到最前|调出来|弹到前面|放到前面|打开我.*任务栏)', _tp) and not re.search(r'(插入|改成|填充|颜色|文字|字体|字号|对齐|保存为|另存)', _tp):
                            _chk_apps = [
                                (('ppt', '演示文稿', 'powerpoint'), ('powerpnt', 'wps', 'wpp'), '演示文稿'),
                                (('word',), ('winword',), 'Word'),
                                (('excel', '表格'), ('excel',), 'Excel'),
                                (('微信',), ('weixin', 'wechat'), '微信'),
                                (('qq',), ('qq',), 'QQ'),
                                (('腾讯会议',), ('wemeetapp', 'wemeet'), '腾讯会议'),
                            ]
                            for _ks, _exes, _wlabel in _chk_apps:
                                if any(k in _tp.lower() for k in _ks):
                                    from .focus_track import window_hwnd_info as _whi
                                    from .focus_track import foreground_hwnd as _fgh
                                    _t_tit, _t_exe = _whi(_fgh())
                                    if not any(e in str(_t_exe).lower() for e in _exes):
                                        from .native_win import focus_window as _fw_chk
                                        _msg_c = _fw_chk(_wlabel, dry_run=False)
                                        self._app_done_rejects = int(getattr(self, '_app_done_rejects', 0)) + 1
                                        if int(getattr(self, '_app_done_rejects', 0)) <= 2 and turn < self.cfg.max_turns - 1:
                                            self._done_summary = None
                                            self.feedback.append(
                                                f'SELF-CHECK: your previous action left foreground="{_t_tit}" ({_t_exe}) — NOT {_wlabel}! '
                                                f'System has now brought {_wlabel} to the foreground directly ({_msg_c[:120]}). '
                                                'Look at the next screenshot: if this IS the target window/app user asked for, write done now.'
                                            )
                                            self._log('done_wrong_app_refocused', app=_wlabel, was=str(_t_exe))
                                            continue
                                    break
                    except Exception:
                        pass
                # Self-check guard: never accept `done` while a dropdown palette/menu popup is
                # still open right after clicking (means click missed or only hovered). One retry.
                if sys.platform == "win32" and not self.cfg.dry_run and turn < self.cfg.max_turns and int(getattr(self, "_popup_done_rejects", 0)) < 2:
                    try:
                        from .native_win import foreground_window_desc as _fgw_done
                        _fgw_s = _fgw_done()
                        if any(k in _fgw_s for k in ("Net UI Tool Window", "弹出", "Popup")) or "Net UI Tool Window" in _fgw_s:
                            self._popup_done_rejects = int(getattr(self, "_popup_done_rejects", 0)) + 1
                            self._done_summary = None
                            self.feedback.append(
                                "SELF-CHECK FAILED: the menu/colour palette popup is STILL OPEN on screen "
                                f"(foreground={_fgw_s}) — your colour click did NOT land on a colour swatch, "
                                "so the colour was NOT applied! Do NOT write done. Look at the cyan crosshair "
                                "on the screenshot, read where it landed relative to the desired colour swatch, "
                                "and click the CENTRE of the correct swatch (adjust X/Y from the crosshair)."
                            )
                            self._log("done_self_check_popup_open", turn=turn)
                            continue
                    except Exception:
                        pass
                acted = self._last_mutating_cmd is not None
                if (self.cfg.verify_done or acted) and await self._settle():
                    # The done turn's own action changed nothing on screen
                    # (public #624): that is not done, whatever the summary says.
                    self.print("done refused: the last action changed nothing on screen")
                    self._log("done_check", ok=False, reason="no visible change after the last action")
                    self.feedback.append(
                        "You wrote done, but your last action changed nothing on screen, so it did not take "
                        "effect. If the task was already complete before it, reply with done alone; "
                        "otherwise try another way."
                    )
                    if self._after_repeat(changes0, result):
                        break
                    if turn < self.cfg.max_turns:
                        self._done_summary = None
                        continue
                    result.status, result.summary = "unverified", summary
                    result.error = "model said done but its last action changed nothing on screen (no turns left)"
                    break
                p = await self._verify_done(summary) if (self.cfg.verify_done and getattr(self.decider, 'name', '') != 'local') else None
                result.verified_p = p
                if self.cfg.verify_done and not self.cfg.dry_run and p is None and getattr(self.decider, 'name', '') != 'local':
                    # The action may have succeeded. A missing verdict is no reason to repeat it.
                    result.status, result.summary = "unverified", summary
                    result.error = (
                        f"model said done but the app held the screen until the deadline ({self._verify_held}), "
                        "so it was not checked"
                        if self._verify_held
                        else "model said done but step_done returned no verdict"
                    )
                    break
                if p is not None and p < self.cfg.done_threshold:
                    # Verification already waited for the screen. Count this
                    # attempt before a retry, including a skipped last turn.
                    if not self.cfg.dry_run and self._after_repeat(changes0, result):
                        break
                    if not self.cfg.dry_run and turn < self.cfg.max_turns:
                        self.print(f"not done yet: step_done p={p:.2f} < {self.cfg.done_threshold}, continuing")
                        self.feedback.append(
                            f"Verifier thinks the task is not done yet (p={p:.2f}). Check the screen and continue."
                        )
                        self._done_summary = None
                        continue
                    why = "dry-run: the screen never changes" if self.cfg.dry_run else "no turns left"
                    result.status = "unverified"
                    result.summary = summary
                    result.error = (
                        f"model said done but step_done p={p:.2f} < {self.cfg.done_threshold} "
                        f"(the latest screenshot does not show the claimed effect; {why})"
                    )
                    break
                result.status, result.summary = "done", summary
                break
            # Let the screen react before the next observation.
            await self._settle()
            if self._after_repeat(changes0, result):
                break
        result.turns = turn
        # Clocks still waiting for a screen change are not worth waiting for.
        for w in self._watchers:
            w.cancel()
        await asyncio.gather(*self._watchers, return_exceptions=True)
        self._watchers = []
        await self._let_go_before_exit(f"run ended: {result.status}")
        released = self.executor.release_all()
        if released:
            self.print(f"released held input: {' '.join(e.describe() for e in released)}")
        result.timings = self.timings
        for t in self.timings:
            self._log("timing", **t.to_dict())
        self._log(
            "run_done",
            status=result.status,
            summary=result.summary,
            turns=turn,
            commands=result.commands,
            error=result.error,
        )
        return result


def timing_table(timings: list[ActionTiming]) -> str:
    cols = ["observation", "transport", "inference", "line", "dispatch", "app_response", "feedback", "total"]
    short = ["obs", "net", "inf", "line", "disp", "app", "fb", "total"]
    head = pad("#", 5, ">") + "  " + pad("command", 34) + "".join(pad(s, 7, ">") for s in short)
    rows = [head, "-" * len(head)]
    for t in timings:
        c = t.clocks()
        cells = "".join(pad("-" if c[k] is None else f"{c[k]:.0f}", 7, ">") for k in cols)
        # By columns, not characters: a CJK command is twice as wide as it is
        # long, and cutting it by length pushes every number out of its column.
        cmd = pad(truncate(t.command, 34), 34)
        rows.append(pad(f"{t.turn}.{t.index}", 5) + "  " + cmd + cells)
    return "\n".join(rows)

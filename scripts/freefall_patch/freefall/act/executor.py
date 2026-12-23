"""Executor: runs validated commands as OS input (live) or prints them (dry-run)."""

from __future__ import annotations

import asyncio
import sys
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Callable

from ..clock import SessionClock
from ..commands import ELEMENT_VERBS, Command
from ..safety.killswitch import KillSwitch
from ..types import Frame
from .events import HeldState, OSEvent, plan_events, release_all
from .mapping import Mapping

INPUT_VERBS = {"move", "click", "double", "drag", "scroll", "type", "press", "hold", "release", "wait"}
# Local patch (v14): a `type` line this long on Windows is pasted through the
# clipboard (Ctrl+V) instead of one SendInput per character; the user's own
# clipboard text is restored afterwards. Borrowed from dsh-orb's input_text.
PASTE_MIN_CHARS = 20


def type_refusal(n: int, limit: int) -> str | None:
    """Why a type line of `n` characters is refused where one line types at
    most `limit`, else None."""
    if n <= limit:
        return None
    return (
        f"type of {n} characters refused: this computer types at most {limit} characters in one "
        f"type line. Nothing was typed. Split the text into type lines of at most {limit} characters each."
    )


@dataclass
class ExecResult:
    command: Command
    events: list[OSEvent] = field(default_factory=list)
    posted_t: float | None = None  # session time the last OS event was posted
    # A remote client's own clock when it posted the input (its ack's `at`),
    # comparable with frames' `captured`; None for local input.
    posted_client_t: float | None = None
    injected: bool = False
    error: str | None = None
    opened_app: str | None = None


class Executor:
    def __init__(self, backend, clock: SessionClock, killswitch: KillSwitch | None = None, live: bool = False):
        self.backend = backend
        self.clock = clock
        self.killswitch = killswitch or KillSwitch()
        self.live = live
        self.user_event_count: Callable[[], int] | None = None
        self.held = HeldState()
        # Where the last posted pointer event went, and where the held mouse
        # button went down: release_all lets go there.
        self.pointer: tuple[float, float] | None = None
        self.pressed_at: tuple[float, float] | None = None

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        res = ExecResult(cmd)
        if cmd.verb in ELEMENT_VERBS:
            return await self._execute_element(cmd, frame, res)
        if cmd.verb == "open" and self.live:
            # Opening apps and folders is done by the Freefall app client.
            res.error = "open needs the Freefall app client"
            return res
        if cmd.verb == "copy" and self.live:
            res.error = "copy needs the Freefall app client"
            return res
        if cmd.verb not in INPUT_VERBS:
            res.posted_t = self.clock.now()
            return res
        limit = getattr(self.backend, "max_type_chars", None)
        if cmd.verb == "type" and limit is not None:
            # A backend that types one character at a time (Windows, public
            # #1260) takes at most `limit` per line, as the Windows client.
            # The brain refuses such a line first (Brain.refuses) and goes on;
            # this is the backstop for any other caller.
            res.error = type_refusal(len(cmd.args.get("text", "")), limit)
            if res.error:
                return res
        if (
            cmd.verb == "type"
            and self.live
            and sys.platform == "win32"
            and len(cmd.args.get("text", "")) >= PASTE_MIN_CHARS
        ):
            pasted = await self._paste_text(cmd, frame, res)
            if pasted is not None:
                return pasted
        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(cmd, mapping, deepcopy(self.held))
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _paste_text(self, cmd: Command, frame: Frame | None, res: ExecResult) -> ExecResult | None:
        """Long text on Windows: save the clipboard text, put `text` on the
        clipboard, post Ctrl+V, give the target a moment to read it, then put
        the previous clipboard text back. Returns None (nothing posted) when
        the clipboard cannot be used, so the caller falls back to typing one
        character at a time."""
        try:
            from ..brain.clipfile import get_clipboard_text, set_clipboard_text
        except Exception:
            return None
        text = cmd.args.get("text", "")
        try:
            saved = get_clipboard_text()
        except Exception:
            saved = None
        try:
            set_clipboard_text(text)
        except Exception:
            return None

        def restore() -> None:
            if saved is not None and saved != text:
                try:
                    set_clipboard_text(saved)
                except Exception:
                    pass

        try:
            mapping = Mapping.for_frame(frame) if frame is not None else None
            res.events = plan_events(
                Command("press", {"keys": ["control", "v"]}, "", 0), mapping, deepcopy(self.held)
            )
            await self._post_events(res)
        except BaseException:
            self.release_all()
            restore()
            raise
        if res.error:
            self.release_all()
            restore()
            return res
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        try:
            await asyncio.sleep(0.5)  # let the target app read the clipboard
        finally:
            restore()
        return res

    async def _execute_element(self, cmd: Command, frame: Frame | None, res: ExecResult) -> ExecResult:
        """Run press #N / click #N / type #N "..." / focus #N from the UIA table.

        Live mode re-reads the control now (uia_win.resolve_live) and clicks
        its current centre; a control that vanished, turned disabled or can no
        longer be told apart fails with `stale_target` so the planner gets that
        feedback instead of the old coordinates being clicked. Dry-run plans
        the coordinates recorded in the table without touching UIA."""
        if sys.platform != "win32":
            res.error = "element commands need a client with an element table"
            return res
        if frame is None:
            res.error = "element command without a frame"
            return res
        el = cmd.args.get("element") if isinstance(cmd.args, dict) else None
        if not isinstance(el, dict) or not all(k in el for k in ("x", "y", "w", "h")):
            res.error = "stale_target: element description missing from the table"
            return res
        try:
            if self.live:
                from ..brain.uia_win import resolve_live

                sx, sy = await asyncio.to_thread(resolve_live, el, frame)
            else:
                sx = int(el["x"] + el["w"] // 2)
                sy = int(el["y"] + el["h"] // 2)
        except Exception as exc:
            if type(exc).__name__ == "StaleTarget":
                res.error = f"stale_target: {exc}"
            else:
                res.error = f"element lookup failed: {exc}"
            return res
        text = cmd.args.get("text", "") if cmd.verb == "el_type" else ""
        try:
            mapping = Mapping.for_frame(frame)
            cnt = 2 if cmd.verb == "el_double" else 1
            click = Command("click", {"x": sx, "y": sy, "button": "left", "count": cnt}, "", 0)
            evs = plan_events(click, mapping, deepcopy(self.held))
            if cmd.verb == "el_double":
                # Give Windows enough pause between click 1 and click 2 (80 ms)
                for idx, _ev in enumerate(evs):
                    if _ev.kind == "mouse_down" and idx > 1:
                        evs.insert(idx, OSEvent("sleep", ms=80))
                        break
            if cmd.verb == "el_type":
                limit = getattr(self.backend, "max_type_chars", None)
                if limit is not None and len(text) > limit:
                    res.error = type_refusal(len(text), limit)
                    return res
                evs.append(OSEvent("sleep", ms=80))
                evs += plan_events(Command("type", {"text": text}, "", 0), mapping, deepcopy(self.held))
            res.events = evs
        except Exception as exc:
            res.error = str(exc)
            return res
        try:
            await self._post_events(res)
        except BaseException:
            self.release_all()
            raise
        if res.error:
            self.release_all()
        res.posted_t = self.clock.now()
        res.injected = self.live and res.error is None
        return res

    async def _post_events(self, res: ExecResult) -> None:
        prev: OSEvent | None = None
        count = self.user_event_count if self.live and res.command.verb == "type" else None
        before = count() if count is not None else 0
        posted = 0
        for index, ev in enumerate(res.events, 1):
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            if ev.kind == "sleep":
                await asyncio.sleep(ev.ms / 1000.0)
                continue
            if self.live and prev is not None and prev.kind == "mouse_move" and ev.kind == "mouse_down":
                await asyncio.sleep(0.015)  # let the target see hover before the press
            if self.killswitch.stopped:
                res.error = "stopped by kill switch"
                break
            self.backend.post(ev)
            posted = index
            if self.live and ev.kind == "unicode":
                # Backends pace each chunk synchronously. Let queued stops run
                # before the next chunk or a following command such as Enter.
                await asyncio.sleep(0)
                if self.killswitch.stopped:
                    res.error = "stopped by kill switch"
                    break
                if count is not None and count() != before:
                    res.error = "typing interrupted by user input"
                    break
            if ev.kind == "key_down" and ev.key not in self.held.keys:
                self.held.keys.append(ev.key)
            elif ev.kind == "key_up" and ev.key in self.held.keys:
                self.held.keys.remove(ev.key)
            elif ev.kind == "mouse_down":
                self.held.button = ev.button
                # `hold mouse` goes down where the last move left the pointer.
                self.pressed_at = (ev.x, ev.y) if ev.x is not None and ev.y is not None else self.pointer
            elif ev.kind == "mouse_up":
                self.held.button = None
                self.pressed_at = None
            if ev.x is not None and ev.y is not None:
                self.pointer = (ev.x, ev.y)
            prev = ev
        if self.live and res.error:
            # The CLI reports these events as posted. Omit the unsent tail.
            del res.events[posted:]

    def release_all(self) -> list[OSEvent]:
        """Let go of every held key and button: Esc twice, a stop, a failed
        line, a lost screen or the end of a run. A held mouse button is
        dragged back to where it went down and let go there, since a button
        fires where it is released. Posts even after the kill switch: it only
        lets go. A `release all` line from the planner is planned like any
        line and lets go where the pointer is."""
        back = self.pressed_at if self.held.button else None
        self.pressed_at = None
        evs = release_all(self.held)
        if back is not None:
            x, y = back
            evs = [OSEvent("mouse_drag", x, y, button=evs[0].button)] + [
                OSEvent("mouse_up", x, y, button=e.button) if e.kind == "mouse_up" else e for e in evs
            ]
            self.pointer = back
        for ev in evs:
            try:
                self.backend.post(ev)
            except Exception:
                pass
        return evs

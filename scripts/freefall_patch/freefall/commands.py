"""Line-command grammar, incremental parser and validation.

One command per line; a line is executed as soon as its newline arrives.

    move X Y            click X Y [left|right|middle] [xN]     double X Y
    drag X1 Y1 X2 Y2    scroll X Y DX DY                        type "text"
    press KEY[+KEY]     hold KEY | release KEY                  wait MS
    hold mouse [left|right|middle] | release mouse
    inspect X Y W H     say "short spoken reply"                done "summary"
    task add "..." | task activate ID | task done ID | note "..."
    point "Click the Apply button"   (hand one mouse step to the pointer lane)
    open "Safari" | open "Downloads"  (open or bring forward an app, or open a
                                       folder; the client resolves the name)
    copy X Y W H        (copy that part of the screenshot to the clipboard as
                         an image; the brain crops the frame, the client only
                         puts the picture on the clipboard)
    press #N | click #N  type #N "text"  focus #N   (act on element N of the
                                                     accessibility table)
    point X Y ["label"] | point #N ["label"]        (Guide: show, never act)
    circle X Y R    arrow X1 Y1 X2 Y2    highlight X Y W H    clear
    box, ellipse, line, stroke, step, label, card, text, pen, marker, erase,
    answer                                          (drawings and the answer
                                                     card on the overlay, see
                                                     draw.py; an `ink ` prefix
                                                     is accepted)

Coordinates are screenshot pixels. Element lines are valid only when the
parser has the element table the model was shown (`elements=`); the id must
be in it. They carry no coordinates: the client acts on the element itself. The parser is lenient with what models
actually write: bullets, numbering, backticks, code fences, commas between
numbers, `click(10, 20)` and smart quotes are accepted. Prose lines that do
not start with a verb are ignored (kept in `LineParser.prose`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Union

from . import draw
from .act.keys import MODIFIERS, normalize_key, parse_combo
from .open_links import link_error

# Every drawing verb (draw.py); the `ink ` prefix takes any of them.
INK_VERBS = draw.DRAW_VERBS
VERBS = {
    "move",
    "click",
    "double",
    "drag",
    "scroll",
    "type",
    "press",
    "hold",
    "release",
    "wait",
    "inspect",
    "say",
    "done",
    "task",
    "note",
    "point",
    "focus",
    "open",
    "ink",
    "copy",
    "clipboard",
    "window",
    "close",
    "fullscreen",
    "restore",
    "maximize",
    "web",
    "shell",
    "materials",
    "settle",
    "waitfor",
    "office",
} | INK_VERBS
VERB_ALIASES = {
    "doubleclick": "double",
    "double_click": "double",
    "dblclick": "double",
    "rightclick": "click",
    "right_click": "click",
    "mouse_move": "move",
    "hover": "move",
    "key": "press",
    "hotkey": "press",
    "keypress": "press",
    "sleep": "wait",
    "finish": "done",
    "write": "type",
    "sh": "shell",
} | draw.DRAW_ALIASES
# Commands that change the outside world (used by safety and timing).
# Element commands (internal verbs; the wire line is `press #N`, `type #N "..."`,
# `focus #N`). They act on an accessibility element by its id in the table.
ELEMENT_VERBS = {"el_press", "el_double", "el_type", "el_focus"}
MUTATING = {"click", "double", "drag", "type", "press", "hold", "scroll", "open", "close", "maximize", "restore", "fullscreen", "copy"} | ELEMENT_VERBS
POINTER = {"move", "click", "double", "drag", "scroll", "inspect"}
# Mouse drawing in one turn, enforced by the brain where lines run (not only
# said in the prompt): at most this many strokes (a `drag` line, or a `hold
# mouse` ... `release mouse` path), and at most this many `move` points while
# the button is held. Past either, the rest of the turn is skipped (a release
# that lets go of a held button still runs) and the model goes on next turn.
MAX_STROKES_PER_TURN = 6
MAX_STROKE_POINTS = 40
# Rectangles of the screenshot: X Y W H.
RECT_VERBS = {"inspect", "highlight", "copy"}
# Guide mode shows, it never acts: `point X Y` (point_at), `point #N`
# (el_point), drawings and the answer card only draw on the client's overlay.
SHOW_VERBS = {"point_at", "el_point"} | draw.ALL_DRAW_VERBS
# Element-id lines the client resolves in its table (acting or not).
ELEMENT_REF_VERBS = ELEMENT_VERBS | {"el_point"} | draw.ELEMENT_DRAW_VERBS
# Lines with screenshot coordinates (grid conversion, stale checks).
COORD_VERBS = POINTER | {"point_at", "circle", "arrow", "highlight", "copy"}
# Everything Guide mode lets through. Anything else (including `open`) is
# refused in code (brain and client), so a verb added later is refused until
# it is listed here.
GUIDE_VERBS = {"say", "done", "note", "task", "wait", "inspect"} | SHOW_VERBS
STRING_VERBS = {"type", "say", "done", "note", "point", "open", "close", "maximize", "restore", "clipboard", "window", "shell", "materials", "waitfor", "office"}
WEB_ACTIONS = {"open", "sync", "click", "fill", "select", "read", "extract", "close"}
MAX_WAIT_MS = 10_000
MAX_SHELL_CHARS = 2000  # local patch (v15): one guarded shell/code command line
MIN_COPY_PX = 8  # copy X Y W H: smaller than this is a slip, not a picture
MAX_TYPE_CHARS = 2_000
MAX_POINT_CHARS = 200
MAX_OPEN_CHARS = 200
MAX_LABEL_CHARS = 120
MAX_ELEMENT_ID = 100_000
_ELEMENT = re.compile(r"#(\d{1,6})\b(.*)$", re.S)


def quote(text: str) -> str:
    """Double-quoted, with the escapes `_unquote` (and the Swift parser) read."""
    s = text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\t", "\\t")
    return f'"{s}"'


NAME_KEYS = ("title", "label", "placeholder", "help", "id")


def element_name(el: dict) -> str:
    """The element's visible name: title, label, placeholder, help (tooltip),
    then id."""
    for k in NAME_KEYS:
        v = el.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def element_role(el: dict) -> str:
    """AXButton -> button, AXTextField -> textfield."""
    r = str(el.get("role") or "")
    return (r[2:] if r.startswith("AX") else r).lower() or "element"


def element_describe(el: dict) -> str:
    """`button "Send"`; an unnamed element by its nearest named ancestor
    (`button in "Message actions"`). Untrusted app text, name capped at 80."""
    name = element_name(el)
    if name:
        return f"{element_role(el)} {quote(name[:80])}"
    ancestor = el.get("ancestor")
    if isinstance(ancestor, str) and ancestor.strip():
        return f"{element_role(el)} in {quote(ancestor.strip()[:80])}"
    return element_role(el)


def element_names(el: dict) -> list[str]:
    """Every name the element goes by, for the safety gate's name floor: all
    of title, label, placeholder, help and id (an icon button titled "🗑"
    may have id "delete-button"), and the nearest named ancestor when the
    element has no name of its own."""
    out = [v.strip() for k in NAME_KEYS if isinstance(v := el.get(k), str) and v.strip()]
    if not out and isinstance(a := el.get("ancestor"), str) and a.strip():
        out.append(a.strip())
    return out


def element_dialog(el: dict) -> str:
    """The title and text of the dialog, sheet or alert the element
    sits in (`Delete "Report 12"? This cannot be undone.`), or ""."""
    d = el.get("dialog")
    return d.strip() if isinstance(d, str) else ""


def command_element(cmd: "Command") -> dict | None:
    return cmd.args.get("element") if cmd.verb in ELEMENT_REF_VERBS else None


def element_text(cmd: "Command") -> str:
    """What an element id stands for: `button "Send"` (name capped at 80
    characters), or "" for other commands. Role and name come from the
    target app, so callers treat this as untrusted app text."""
    el = command_element(cmd)
    return element_describe(el) if el else ""


def describe_command(cmd: "Command") -> str:
    """The line plus what an element id stands for, for the confirmation pill
    and logs: `press #12 (button "Send")`."""
    what = element_text(cmd)
    return f"{cmd.raw} ({what})" if what else cmd.raw


@dataclass
class Command:
    verb: str
    args: dict[str, Any]
    raw: str
    index: int = 0
    # The line as the model wrote it, when `raw` was rewritten (coordinates
    # converted from the model's grid). Shown back to that model.
    source: str | None = None

    def summary(self) -> str:
        return self.raw

    @property
    def as_written(self) -> str:
        return self.source or self.raw


@dataclass
class Rejected:
    raw: str
    reason: str
    index: int = 0


Parsed = Union[Command, Rejected]

_PREFIX = re.compile(r"^\s*(?:[-*•>]+\s*|\d+[.)]\s+|`+)?")
_NUM = r"-?\d+(?:\.\d+)?"
_SMART = str.maketrans({"“": '"', "”": '"', "„": '"', "‘": "'", "’": "'"})


def _unquote(text: str) -> str:
    s = text.strip()
    if len(s) >= 5 and s[0] == '"' and s[-1] == '"' and re.match(r'^"([a-zA-Z]:\\|.*:\\)"$', s):
        return s[1:-1]  # keep literal trailing backslash: "C:\" -> C:\
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        s = s[1:-1]
        out, i = [], 0
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}.get(nxt, "\\" + nxt))
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out)
    return s


def _unterminated_quote(text: str) -> bool:
    """True when `text` opens a quote that never closes (a cut-off line)."""
    s = text.strip()
    if not s or s[0] not in "\"'":
        return False
    # Windows drive root "C:\" -> the trailing \" is a path backslash + closing quote
    if len(s) >= 5 and s[-2:] == '\\"' and re.match(r'^"([a-zA-Z]:\\|.*:\\)"$', s):
        return False
    i = 1
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == s[0]:
            return False
        i += 1
    return True


def _clean(line: str) -> str:
    s = line.translate(_SMART).strip()
    s = _PREFIX.sub("", s, count=1)
    s = s.rstrip("`").strip()
    # click(10, 20) / click 10,20 -> click 10 20
    s = re.sub(r"^([A-Za-z_]+)\((.*)\)\s*;?$", r"\1 \2", s)
    return s


def _nums(tokens: list[str], n: int) -> list[int] | None:
    if len(tokens) < n:
        return None
    out = []
    for t in tokens[:n]:
        if not re.fullmatch(_NUM, t):
            return None
        value = float(t)
        if not -(2**31) <= value <= 2**31 - 1:
            return None
        out.append(round(value))
    return out


def _label(tail: str) -> str | None:
    """An optional quoted label after a point: "" when absent, None when the
    tail is not one short quoted string."""
    tail = tail.strip()
    if tail.startswith(":"):
        tail = tail[1:].strip()
    if not tail:
        return ""
    if not (len(tail) >= 2 and tail[0] in "\"'" and tail[-1] == tail[0]):
        return None
    text = " ".join(_unquote(tail).split())
    if len(text) > MAX_LABEL_CHARS or not text.isprintable():
        return None
    return text


def _element_line(verb: str, verb_raw: str, verb_word: str, rest: str, raw: str, index: int, elements) -> Parsed | None:
    """`press #N`, `click #N`, `type #N "text"`, `focus #N`, `point #N "label"`."""

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    m = _ELEMENT.match(rest)
    if not m:
        return None if verb_word[0].isupper() else bad(f"{verb} needs #N (an element id from the table)")
    n, tail = int(m.group(1)), m.group(2).strip()
    if not 1 <= n <= MAX_ELEMENT_ID:
        return bad(f"no element #{n} in the table")
    text = None
    label = None
    if verb == "point":
        label = _label(tail)
        if label is None:
            return bad('point #N takes an optional quoted label: point #N "label"')
        kind = "el_point"
    elif verb in {"press", "click", "double"}:
        if verb_raw in {"rightclick", "right_click"} or tail:
            return bad("press #N takes no options; use coordinates for right or multiple clicks")
        kind = "el_double" if verb == "double" else "el_press"
    elif verb == "focus":
        if tail:
            return bad("focus #N takes no options")
        kind = "el_focus"
    else:
        if tail.startswith(":"):
            tail = tail[1:].strip()
        if not (len(tail) >= 2 and tail[0] in "\"'" and tail[-1] == tail[0]):
            return bad('type #N needs quoted text: type #N "text"')
        text = _unquote(tail)
        if not text:
            return bad("type needs text")
        if len(text) > MAX_TYPE_CHARS:
            return bad(f"type text longer than {MAX_TYPE_CHARS} chars")
        kind = "el_type"
    if elements is None:
        return bad("no element table this turn; use coordinates")
    el = elements.get(n)
    if not isinstance(el, dict):
        return bad(f"no element #{n} in the table")
    if kind not in {"el_focus", "el_point"} and el.get("enabled") is False:
        return bad(f"element #{n} is disabled")
    args: dict[str, Any] = {"el": n, "element": el, "table": getattr(elements, "table", None)}
    if kind == "el_point":
        args["label"] = label or element_name(el)[:MAX_LABEL_CHARS]
        line = f"point #{n}" + (f" {quote(label)}" if label else "")
    elif text is None:
        _nm = {"el_focus": "focus", "el_double": "double"}.get(kind, "press")
        line = f"{_nm} #{n}"
    else:
        args["text"] = text
        line = f"type #{n} {quote(text)}"
    return Command(kind, args, line, index, source=raw if raw != line else None)


def parse_line(
    line: str, *, width: int | None = None, height: int | None = None, index: int = 0, elements=None
) -> Parsed | None:
    """Parse one line. Returns None for blank lines and prose.

    `elements`: the element table the model was shown this turn (anything
    with `.get(n) -> dict`, optionally `.table` for its id). Without it,
    element lines are rejected so the model falls back to coordinates.
    """
    s = _clean(line)
    if not s or s.startswith("#") or s.startswith("//"):
        return None
    m = re.match(r"([A-Za-z_]+)\b(.*)$", s)
    if not m:
        return None
    verb = m.group(1).lower()
    rest = m.group(2).strip()
    if m.group(1) in ("Wait", "Let", "Actually", "Hmm", "But", "So", "Now", "The", "Let's"):
        return None
    verb_raw = verb
    verb = VERB_ALIASES.get(verb, verb)
    if verb not in VERBS:
        return None
    # A capitalised prose sentence like "Move the mouse to..." has no numbers;
    # treat verb lines that clearly aren't commands as prose, not errors.
    raw = s

    def bad(reason: str) -> Rejected:
        return Rejected(raw=raw, reason=reason, index=index)

    def in_bounds(x: int, y: int) -> bool:
        if width is None or height is None:
            return x >= 0 and y >= 0
        return 0 <= x < width and 0 <= y < height

    verb_word = m.group(1)
    if verb == "ink":
        sub = re.match(r"([A-Za-z_]+)\b(.*)$", rest)
        sub_verb = draw.DRAW_ALIASES.get(sub.group(1).lower(), sub.group(1).lower()) if sub else ""
        if sub_verb not in INK_VERBS:
            return None if verb_word[0].isupper() else bad("ink needs a shape: box, circle, arrow, line, pen, clear...")
        verb, rest = sub_verb, sub.group(2).strip()

    if verb == "focus" or (verb in {"press", "click", "double", "type", "point"} and rest.startswith("#")):
        return _element_line(verb, verb_raw, m.group(1), rest, raw, index, elements)

    if verb == "point" and re.match(_NUM, rest):
        # Guide mode: show a place (the pointer overlay flies there with a label).
        pm = re.match(rf"({_NUM})[\s,]+({_NUM})(.*)$", rest, re.S)
        xy = _nums([pm.group(1), pm.group(2)], 2) if pm else None
        if xy is None:
            return bad('point needs X Y: point X Y "label"')
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        label = _label(pm.group(3))
        if label is None:
            return bad('point X Y takes an optional quoted label: point X Y "label"')
        return Command("point_at", {"x": xy[0], "y": xy[1], "label": label}, raw, index)

    if verb in INK_VERBS:
        return draw.parse(verb, verb_word, rest, raw, index, in_bounds, (width, height), elements, Command)

    if verb == "web":
        # Local patch: browser fast lane via bsk (DOM fill/click/read).
        wm = re.match(r"([A-Za-z][A-Za-z_-]*)(.*)$", rest, re.S)
        if not wm:
            return None if verb_word[0].isupper() else bad(
                "web needs an action: open/sync/click/fill/select/read/extract/close"
            )
        op = wm.group(1).lower()
        wargs = wm.group(2).strip()
        if op not in WEB_ACTIONS:
            return None if verb_word[0].isupper() else bad(
                f"unknown web action {op!r}; use open/sync/click/fill/select/read/extract/close"
            )
        if op in ("open", "click", "fill", "select") and not wargs:
            return bad(f"web {op} needs an argument")
        if verb_word[0].isupper():
            return None
        return Command("web", {"op": op, "rest": wargs}, raw, index)

    if verb in ("maximize", "restore"):
        raw_t = rest.strip()
        if raw_t and len(raw_t) >= 2 and raw_t[0] in ("\"", "'", "「"):
            val = _unquote(raw_t)
        else:
            val = raw_t or "current"
        if len(val) > 120 or "\n" in val:
            return bad(f"{verb} needs a short window name")
        return Command(verb, {"text": val}, f"{verb} {quote(val)}", index, source=raw)
    if verb == "fullscreen":
        return Command("fullscreen", {}, "fullscreen", index, source=raw)

    if verb in STRING_VERBS:
        quoted = len(rest) >= 2 and rest[0] in "\"'" and rest[-1] == rest[0]
        if not quoted and m.group(1)[0].isupper():
            return None  # "Type the query into..." is prose, not a command
        if rest.startswith(":"):
            rest = rest[1:].strip()
        if _unterminated_quote(rest):
            return bad("unterminated quoted string")
        text = _unquote(rest)
        if verb in {"type"} and not text:
            return bad("type needs text")
        if verb == "type" and len(text) > MAX_TYPE_CHARS:
            return bad(f"type text longer than {MAX_TYPE_CHARS} chars")
        if verb == "point" and not (text.strip() and len(text) <= MAX_POINT_CHARS and text.isprintable()):
            return bad(f"point needs one short instruction (1-{MAX_POINT_CHARS} printable chars)")
        if verb == "open":
            if not (text.strip() and len(text) <= MAX_OPEN_CHARS and text.isprintable()):
                return bad(f"open needs an app, folder or link (1-{MAX_OPEN_CHARS} printable chars)")
            if error := link_error(text):
                return bad(error)
        if verb == "clipboard":
            if not (text.strip() and len(text) <= 500 and text.isprintable()):
                return bad('clipboard needs a csv/tsv/txt file path, e.g. clipboard "data.csv"')
        if verb == "window":
            if not (text.strip() and len(text) <= 200 and text.isprintable()):
                return bad('window needs a window title or app name, e.g. window "微信"')
        if verb == "shell":
            if not (text.strip() and len(text) <= MAX_SHELL_CHARS and "\n" not in text and "\r" not in text):
                return bad(f"shell needs one command line (1-{MAX_SHELL_CHARS} chars, no line breaks)")
        if verb == "materials":
            if not (text.strip() and len(text) <= 200 and "\n" not in text and "\r" not in text):
                return bad('materials needs a file name, e.g. materials "报名信息" (optional page: materials "名" 2)')
        if verb == "waitfor":
            # Accept: waitfor "文字" [timeout_ms]
            m_wf = re.match(r'^["\']?(.*?)["\']?\s+(\d{3,4})$', rest)
            t_text = text
            t_ms = 2500
            if m_wf and not rest.endswith(m_wf.group(2)) is False:
                pass
            mm2 = re.match(r'^"((?:[^"\\]|\\.)*)"\s*(\d{3,5})?\s*$', rest) or re.match(r"^'([^']*)'\s*(\d{3,5})?\s*$", rest)
            if mm2:
                t_text = _unquote('"' + mm2.group(1).replace('"', '\\"') + '"')
                if mm2.group(2):
                    t_ms = int(mm2.group(2))
            else:
                t_text = _unquote(rest)
            if not (200 <= t_ms <= 6000):
                return bad("waitfor timeout must be 200-6000 ms")
            if not (t_text.strip() and len(t_text) <= 80 and "\n" not in t_text and "\r" not in t_text):
                return bad('waitfor needs a text label to wait for, e.g. waitfor "确定" 2000')
            return Command("waitfor", {"text": t_text, "timeout_ms": t_ms}, f"waitfor {quote(t_text)} {t_ms}", index, source=raw)
        return Command(verb, {"text": text}, raw, index)

    tokens = [t for t in re.split(r"[\s,]+", rest) if t]

    if verb in {"move", "double"}:
        xy = _nums(tokens, 2)
        if xy is None:
            return bad(f"{verb} needs X Y") if tokens and re.match(_NUM, tokens[0]) else None
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        return Command(verb, {"x": xy[0], "y": xy[1]}, raw, index)

    if verb == "click":
        xy = _nums(tokens, 2)
        if xy is None:
            return bad("click needs X Y") if tokens and re.match(_NUM, tokens[0]) else None
        if not in_bounds(*xy):
            return bad(f"point {xy[0]},{xy[1]} outside screenshot")
        button = "right" if verb_raw in {"rightclick", "right_click"} else "left"
        count = 1
        for t in tokens[2:]:
            tl = t.lower()
            if tl in {"left", "right", "middle"}:
                button = tl
            elif re.fullmatch(r"x[1-3]", tl):
                count = int(tl[1:])
            else:
                return bad(f"unknown click option {t!r}")
        if not 1 <= count <= 3:
            return bad("click count must be 1-3")
        return Command("click", {"x": xy[0], "y": xy[1], "button": button, "count": count}, raw, index)

    if verb == "drag":
        v = _nums(tokens, 4)
        if v is None:
            return bad("drag needs X1 Y1 X2 Y2")
        if not (in_bounds(v[0], v[1]) and in_bounds(v[2], v[3])):
            return bad("drag point outside screenshot")
        return Command("drag", {"x1": v[0], "y1": v[1], "x2": v[2], "y2": v[3]}, raw, index)

    if verb == "scroll":
        v = _nums(tokens, 4)
        if v is None:
            return bad("scroll needs X Y DX DY")
        if not in_bounds(v[0], v[1]):
            return bad("scroll point outside screenshot")
        return Command("scroll", {"x": v[0], "y": v[1], "dx": v[2], "dy": v[3]}, raw, index)

    if verb == "inspect":
        v = _nums(tokens, 4)
        if v is None:
            return bad("inspect needs X Y W H")
        if v[2] <= 0 or v[3] <= 0:
            return bad("inspect needs positive W H")
        return Command("inspect", {"x": v[0], "y": v[1], "w": v[2], "h": v[3]}, raw, index)

    if verb == "copy":
        v = _nums(tokens, 4)
        if v is None:
            return bad("copy needs X Y W H")
        if v[2] < MIN_COPY_PX or v[3] < MIN_COPY_PX:
            return bad(f"copy needs W and H of at least {MIN_COPY_PX}")
        if not in_bounds(v[0], v[1]):
            return bad("copy region starts outside screenshot")
        return Command("copy", {"x": v[0], "y": v[1], "w": v[2], "h": v[3]}, raw, index)

    if verb == "press":
        if not tokens:
            return bad("press needs KEY[+KEY]")
        combo = parse_combo(rest.replace(" ", "")) if "+" in rest else parse_combo(tokens[0])
        if combo is None:
            return bad(f"unknown key in {rest!r}")
        return Command("press", {"keys": combo}, raw, index)

    if verb in {"hold", "release"}:
        if not tokens:
            return bad(f"{verb} needs KEY")
        if tokens[0].lower() == "mouse":
            # hold mouse [left|right|middle] / release mouse: press or release a
            # button at the current pointer (pair with move for drags).
            button = tokens[1].lower() if len(tokens) > 1 else "left"
            if button not in {"left", "right", "middle"}:
                return bad(f"unknown mouse button {tokens[1]!r}")
            return Command(verb, {"key": "mouse", "button": button, "modifier": False}, raw, index)
        key = normalize_key(tokens[0])
        if key is None:
            if verb == "release" and tokens[0].lower() == "all":
                return Command("release", {"key": "all"}, raw, index)
            return bad(f"unknown key {tokens[0]!r}")
        return Command(verb, {"key": key, "modifier": key in MODIFIERS}, raw, index)

    if verb == "wait":
        rest_probe = rest.strip().strip('"').strip("'")
        if not re.fullmatch(r"\d+", rest_probe):
            return None  # inner monologue ("Wait — ..."), treat as prose (never batch-abort)
        v = _nums(tokens, 1)
        if v is None:
            return bad("wait needs MS")
        if not 0 <= v[0] <= MAX_WAIT_MS:
            return bad(f"wait must be 0-{MAX_WAIT_MS} ms")
        return Command("wait", {"ms": v[0]}, raw, index)

    if verb == "settle":
        ms = 1500
        if tokens:
            v = _nums(tokens[:1], 1)
            if v is None:
                return bad("settle takes optional timeout MS, e.g. settle 1200")
            ms = v[0]
        if not 200 <= ms <= 6000:
            return bad("settle timeout must be 200-6000 ms")
        return Command("settle", {"ms": ms}, f"settle {ms}", index, source=raw)

    if verb == "task":
        sub, _, tail = rest.partition(" ")
        sub = sub.lower()
        if sub == "add":
            if _unterminated_quote(tail):
                return bad("unterminated quoted string")
            text = _unquote(tail)
            if not text:
                return bad("task add needs text")
            return Command("task", {"op": "add", "text": text}, raw, index)
        if sub in {"activate", "done"}:
            tid = tail.strip().strip('"')
            if not re.fullmatch(r"[0-9]{1,18}", tid):
                return bad(f"task {sub} needs a numeric ID")
            return Command("task", {"op": sub, "id": int(tid)}, raw, index)
        return bad("task needs add|activate|done")

    return None


# --------------------------------------------------------------- coordinates
# How a model writes X and Y. "pixels": screenshot pixels (the grammar's
# native space). "norm1000": a 0-1000 grid over the screenshot, x then y,
# used by Gemini and Qwen3-VL. Lines in "norm1000" are
# validated on the grid, then converted to the frame's pixels (the whole
# display or the app crop, whichever the frame is) and rewritten, so the
# safety gate, the logs and the client only ever see pixels.
PIXELS, NORM1000 = "pixels", "norm1000"
COORDINATE_SPACES = (PIXELS, NORM1000)
GRID = 1000


def grid_to_px(value: int, size: int) -> int:
    """0-1000 grid -> [0, size - 1] pixels (same rule as Gemini computer use)."""
    v = max(0, min(GRID - 1, value))
    return max(0, min(size - 1, int(v / GRID * size)))


def grid_len_to_px(value: int, size: int) -> int:
    """A width or height on the grid -> pixels, at least 1."""
    return max(1, round(max(0, min(GRID, value)) / GRID * size))


def format_command(cmd: Command) -> str:
    """Canonical line for a pointer command (used after a coordinate change)."""
    if cmd.verb in draw.ALL_DRAW_VERBS:
        return draw.format_line(cmd)
    a = cmd.args
    if cmd.verb in {"move", "double"}:
        return f"{cmd.verb} {a['x']} {a['y']}"
    if cmd.verb == "click":
        tail = f" {a['button']}" + (f" x{a['count']}" if a["count"] > 1 else "")
        return f"click {a['x']} {a['y']}{tail}"
    if cmd.verb == "drag":
        return f"drag {a['x1']} {a['y1']} {a['x2']} {a['y2']}"
    if cmd.verb == "scroll":
        return f"scroll {a['x']} {a['y']} {a['dx']} {a['dy']}"
    if cmd.verb in RECT_VERBS:
        return f"{cmd.verb} {a['x']} {a['y']} {a['w']} {a['h']}"
    if cmd.verb == "point_at":
        return f"point {a['x']} {a['y']}" + (f" {quote(a['label'])}" if a.get("label") else "")
    if cmd.verb == "circle":
        return f"circle {a['x']} {a['y']} {a['r']}"
    if cmd.verb == "arrow":
        return f"arrow {a['x1']} {a['y1']} {a['x2']} {a['y2']}"
    return cmd.raw


def grid_to_frame(cmd: Command, width: int, height: int) -> Parsed:
    """Convert a command written on the 0-1000 grid to frame pixels.

    Points, inspect and highlight sizes are scaled; a circle's radius is
    scaled by the mean of the frame's width and height (the grid stretches
    the two axes differently). Scroll amounts (DX DY) stay as they are, since
    the grammar defines them as an amount to scroll, not a place.
    """
    if cmd.verb in draw.ALL_DRAW_VERBS:
        return draw.to_frame(cmd, width, height)
    if cmd.verb not in COORD_VERBS:
        return cmd
    a = dict(cmd.args)
    for kx, ky in (("x", "y"), ("x1", "y1"), ("x2", "y2")):
        if kx in a:
            a[kx], a[ky] = grid_to_px(a[kx], width), grid_to_px(a[ky], height)
    if cmd.verb in RECT_VERBS:
        a["w"], a["h"] = grid_len_to_px(a["w"], width), grid_len_to_px(a["h"], height)
    if cmd.verb == "circle":
        a["r"] = grid_len_to_px(a["r"], round((width + height) / 2))
    out = Command(cmd.verb, a, cmd.raw, cmd.index, source=cmd.raw)
    out.raw = format_command(out)
    return out


@dataclass
class LineParser:
    """Feed streamed text; get complete, validated commands back immediately.

    `width`/`height` are the frame's pixel size. With `space="norm1000"` the
    model's numbers are read on a 0-1000 grid and converted to that size.
    """

    width: int | None = None
    height: int | None = None
    buffer: str = ""
    count: int = 0
    in_fence: bool = False
    prose: list[str] = field(default_factory=list)
    space: str = PIXELS
    elements: Any = None  # the element table shown to the model this turn

    def __post_init__(self) -> None:
        if self.space not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space {self.space!r}; use one of {COORDINATE_SPACES}")
        if self.space == NORM1000 and not (self.width and self.height and self.width > 0 and self.height > 0):
            # Without the frame size, grid points cannot be converted and
            # would reach the client as if they were pixels.
            raise ValueError(f"{NORM1000} needs the frame width and height, got {self.width}x{self.height}")

    def feed(self, chunk: str) -> list[Parsed]:
        # Models occasionally emit literal HTML line-break tags (`<br>`, `</br>`, `<br/>`) between command
        # lines (e.g. `settle 2500</br>`). Treat them as newlines so commands never glue together or
        # get rejected as invalid `settle` arguments.
        chunk = re.sub(r"</?br\s*/?>", "\n", chunk, flags=re.I)
        self.buffer += chunk
        out: list[Parsed] = []
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            out.extend(self._line(line))
        return out

    def flush(self) -> list[Parsed]:
        line, self.buffer = self.buffer, ""
        return self._line(line) if line.strip() else []

    def _line(self, line: str) -> list[Parsed]:
        # Strip trailing HTML tags outside quotes (e.g. `settle 2500</br>` or `press return</div>`)
        if "<" in line:
            line = re.sub(r'</?(?:br|div|span|p|li)\s*/?>', ' ', line, flags=re.I)
        stripped = line.strip()
        if stripped.startswith("```"):
            self.in_fence = not self.in_fence
            rest = stripped.lstrip("`").strip()
            # ```text  -> language tag, ignore; ```click 1 2``` -> command
            if not rest or re.fullmatch(r"[A-Za-z0-9_-]+", rest) and rest.lower() not in VERBS:
                return []
            line = rest
        if self.space == NORM1000:
            # Validate on the grid (0..1000 inclusive), then convert.
            p = parse_line(line, width=GRID + 1, height=GRID + 1, index=self.count, elements=self.elements)
            if isinstance(p, Command):
                p = grid_to_frame(p, self.width, self.height)
        else:
            p = parse_line(line, width=self.width, height=self.height, index=self.count, elements=self.elements)
        if p is None:
            if stripped:
                self.prose.append(stripped)
            return []
        self.count += 1
        return [p]


def parse_all(
    text: str, *, width: int | None = None, height: int | None = None, space: str = PIXELS, elements=None
) -> list[Parsed]:
    p = LineParser(width=width, height=height, space=space, elements=elements)
    return p.feed(text) + p.flush()


def coordinate_space(provider, override: str | None = None) -> str:
    """The space a planner writes coordinates in: `override` (config) when it
    names a space, else the provider's own `coordinate_space`, else pixels."""
    if override and override != "auto":
        if override not in COORDINATE_SPACES:
            raise ValueError(f"unknown coordinate space {override!r}; use auto or one of {COORDINATE_SPACES}")
        return override
    space = getattr(provider, "coordinate_space", PIXELS)
    return space if space in COORDINATE_SPACES else PIXELS


def model_space(model: str) -> str:
    """Convention by model id, for adapters that serve many vendors' models."""
    model = model.lower()
    # Qwen3-VL, Qwen3.5 and Holo3 (H Company's Qwen3.5 fine-tune, e.g.
    # holo-3.1) point on a 0-1000 grid. Qwen2.5-VL uses pixels.
    name = model.rsplit("/", 1)[-1]
    if re.match(r"(?:qwen3-vl|qwen3\.5|holo-?3(?:\.\d+)?)(?:$|[:-])", name):
        return NORM1000
    return NORM1000 if "gemini" in model else PIXELS

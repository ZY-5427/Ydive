"""Convert DeepSeek's native DSML / tool-call XML markup into Freefall command lines.

Some DeepSeek / compatible endpoints occasionally emit their internal tool-call
markup inside `content` (e.g. `<｜｜DSML｜｜ calls>...<｜｜DSML｜｜ invoke name="wait">
<｜｜DSML｜｜ parameter name="value" string="true">500</｜｜DSML｜｜ parameter>...`)
instead of plain command lines. Feeding that to `LineParser` yields zero commands
and wastes a multi-second model round-trip.

`DSMLFilter` sits between the provider stream and `LineParser`: plain text passes
through untouched (with tiny lookbehind only when a partial DSML tag starts),
and each complete `<invoke ...>...</invoke>` block is translated into one plain
command line the moment its closing tag arrives.
"""

from __future__ import annotations

import html
import json
import re

# Matches <｜｜DSML｜｜ or <|DSML|> or full/half-width pipe variants
_TAG = re.compile(
    r"<\s*(?:[｜|]+\s*DSML\s*[｜|]+|DSML)\s*([^<>]*)>",
    re.I,
)
_INVOKE_NAME = re.compile(r'name\s*=\s*"([^"]+)"', re.I)
_PARAM_NAME = re.compile(r'name\s*=\s*"([^"]+)"', re.I)
_PARAM_IS_STR = re.compile(r'string\s*=\s*"([^"]+)"', re.I)
_XML_ESCAPE = re.compile(r"&(?:quot|amp|lt|gt|apos);")

_QUOTED_VERBS = {"type", "say", "done", "note", "open", "window", "close", "maximize", "restore", "shell", "materials", "waitfor", "point"}


def _clean_tag_text(s: str) -> str:
    return s.replace("｜", "|").replace("<", "").replace(">", "").strip()


def convert_invoke(invoke_name: str, params: list[tuple[str, str, bool]]) -> str:
    """Map one DSML invoke(name, params) to a plain command line (best effort)."""
    verb = (invoke_name or "").strip().lower()
    if not verb:
        return ""
    values = [v for (n, v, is_s) in params if n in ("value", "text", "content", "input", "command", "") or len(params) == 1]
    if not values:
        values = [v for (_, v, _) in params]
    # Known explicit arg names (click X Y etc.)
    if verb in ("click", "double", "move", "point"):
        by_name = {n: v for (n, v, _) in params}
        xs = by_name.get("x") or by_name.get("X") or (values[0] if values else "")
        ys = by_name.get("y") or by_name.get("Y") or (values[1] if len(values) > 1 else "")
        if xs and ys:
            extra = ""
            b = by_name.get("button") or ""
            if b and b != "left":
                extra = f" {b}"
            return f"{verb} {xs} {ys}{extra}"
    if verb in ("scroll",):
        vals = " ".join(v for (_, v, _) in params)
        return f"{verb} {vals}".strip()
    out_args: list[str] = []
    for (n, v, is_s) in params:
        v = v.strip("\r\n")
        if not v:
            continue
        # Numbers and key names stay bare; strings get quoted for STRING_VERBS
        if verb in _QUOTED_VERBS:
            if verb in ("waitfor", "type", "say", "done", "open", "window", "close") or is_s or not re.fullmatch(r"-?\d+", v):
                out_args.append('"' + v.replace('"', '\\"') + '"')
            else:
                out_args.append(v)
        elif is_s and not re.fullmatch(r"-?\d+(\s+-?\d+)*", v) and verb != "press":
            out_args.append('"' + v.replace('"', '\\"') + '"')
        else:
            out_args.append(v)
    return (verb + " " + " ".join(out_args)).strip()


def convert_markup_text(text: str) -> str:
    """Non-streaming helper: convert every complete DSML invoke block in `text`."""
    if "DSML" not in text:
        return text
    out: list[str] = []
    pos = 0
    for m in _TAG.finditer(text):
        head = _clean_tag_text(m.group(1))
        if head.startswith("invoke") and 'name=' in head:
            nm = _INVOKE_NAME.search(head)
            inv_name = nm.group(1) if nm else ""
            # find matching </... invoke>
            tail = text[m.end():]
            close_m = re.search(r"<\s*/\s*(?:[｜|]+\s*DSML\s*[｜|]+|DSML)\s*invoke\s*>", tail, re.I)
            if not close_m:
                continue
            body = tail[:close_m.start()]
            params: list[tuple[str, str, bool]] = []
            for pm in re.finditer(
                r"<\s*(?:[｜|]+\s*DSML\s*[｜|]+|DSML)\s*parameter([^>]*)>(.*?)</\s*(?:[｜|]+\s*DSML\s*[｜|]+|DSML)\s*parameter\s*>",
                body,
                re.I | re.S,
            ):
                attrs, pval = pm.group(1), pm.group(2).strip()
                pn = _PARAM_NAME.search(attrs)
                ps = _PARAM_IS_STR.search(attrs)
                params.append((pn.group(1) if pn else "", pval, (ps.group(1).lower() == "true") if ps else False))
            cmd = convert_invoke(inv_name, params)
            if cmd:
                out.append(cmd)
    if not out:
        # Maybe the model wrote clean lines between DSML wrappers; strip wrapper tags
        cleaned = re.sub(r"</?\s*[｜|]+\s*DSML\s*[｜|]+[^>]*>", "\n", text)
        lines = [ln.strip() for ln in cleaned.splitlines() if ln.strip() and not ln.strip().startswith("<")]
        return "\n".join(lines)
    return "\n".join(out)


class DSMLFilter:
    """Streaming wrapper: feed raw model text chunks, get plain command text out."""

    def __init__(self) -> None:
        self.buf = ""
        self.in_dsml = False
        self.used = False

    def feed(self, chunk: str) -> str:
        self.buf += chunk
        out: list[str] = []
        while self.buf:
            if not self.in_dsml:
                idx = self._find_open(self.buf)
                if idx < 0:
                    # Hold back a small tail in case '<｜｜DSML' is split across chunks
                    hold = self._tail_hold(self.buf)
                    emit, self.buf = self.buf[: len(self.buf) - hold], self.buf[len(self.buf) - hold:]
                    if emit:
                        out.append(emit)
                    break
                # Emit plain text before the DSML block (strip blank wrapper lines)
                before = self.buf[:idx]
                before_clean = "\n".join(ln for ln in before.splitlines() if ln.strip()) + ("\n" if before.strip() else "")
                if before_clean:
                    out.append(before_clean)
                self.buf = self.buf[idx:]
                self.in_dsml = True
                self.used = True
            # Inside a DSML region: try to close off a complete <invoke ...>...</invoke>
            # or end of the <calls> block
            close_call = re.search(r"<\s*/\s*[｜|]+\s*DSML\s*[｜|]+\s*calls\s*>", self.buf, re.I)
            if close_call:
                segment = self.buf[:close_call.end()]
                self.buf = self.buf[close_call.end():]
                conv = convert_markup_text(segment)
                if conv.strip():
                    out.append(conv.strip() + "\n")
                self.in_dsml = False
                continue
            # Emit individual completed invokes so steps still execute while streaming
            inv_end = re.search(r"</\s*[｜|]+\s*DSML\s*[｜|]+\s*invoke\s*>", self.buf, re.I)
            if inv_end and 'name="' in self.buf[:inv_end.end()]:
                first_open = re.search(r"<\s*[｜|]+\s*DSML\s*[｜|]+\s*invoke\b", self.buf, re.I)
                if first_open and first_open.start() < inv_end.start():
                    segment = self.buf[:inv_end.end()]
                    self.buf = self.buf[inv_end.end():]
                    conv = convert_markup_text(segment)
                    if conv.strip():
                        out.append(conv.strip() + "\n")
                    continue
            if len(self.buf) > 20000:  # safety valve: never buffer forever
                conv = convert_markup_text(self.buf)
                self.buf = ""
                self.in_dsml = False
                if conv.strip():
                    out.append(conv.strip() + "\n")
            break
        return "".join(out)

    def flush(self) -> str:
        tail = self.buf
        self.buf = ""
        self.in_dsml = False
        if not tail:
            return ""
        if "DSML" in tail:
            conv = convert_markup_text(tail)
            return (conv.strip() + "\n") if conv.strip() else ""
        return tail

    @staticmethod
    def _find_open(s: str) -> int:
        for m in _TAG.finditer(s):
            if _clean_tag_text(m.group(1)).lower().startswith("calls") or _clean_tag_text(m.group(1)).lower().startswith("invoke"):
                return m.start()
        return -1

    @staticmethod
    def _tail_hold(s: str) -> int:
        # Keep up to 24 trailing chars only if they look like the start of a DSML tag
        for k in range(min(24, len(s)), 0, -1):
            sub = s[-k:]
            if sub.startswith("<") and re.fullmatch(r"<\s*[｜|]*\s*D?S?M?L?.*", sub):
                if ">" not in sub and (len(sub) < 8 or "dsml" in sub.lower().replace("｜", "|")):
                    return k
        return 0


def tool_call_to_line(name: str, arguments: str | dict) -> str:
    """Convert an OpenAI `tool_calls` function call into a plain command line."""
    if isinstance(arguments, str):
        try:
            args = json.loads(arguments or "{}")
        except Exception:
            return (name + " " + arguments).strip()
    else:
        args = dict(arguments or {})
    n = (name or "").strip().lower()
    if not args:
        return n
    if n in ("click", "double", "move"):
        x, y = args.get("x", ""), args.get("y", "")
        b = args.get("button", "")
        return f"{n} {x} {y}" + (f" {b}" if b and b != "left" else "")
    if n in _QUOTED_VERBS:
        t = str(args.get("text") or args.get("value") or args.get("content") or args.get("query") or "")
        if t:
            return f'{n} "{t}"'
    if "keys" in args and isinstance(args["keys"], list):
        return f"{n} " + "+".join(str(k) for k in args["keys"])
    if "value" in args:
        return f"{n} {args['value']}"
    return n + " " + " ".join(str(v) for v in args.values())

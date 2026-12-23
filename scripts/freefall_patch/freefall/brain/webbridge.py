"""Browser fast lane for the local voice patch: drives BrowserSkill CLI (bsk.exe).

`web open "url"` returns the page's settled VOM (numbered @eN refs), and
`web fill @eN "value"`, `web click @eN`, `web select @eN "value"`, `web read`,
`web extract table|list|discover`, `web sync`, `web close` act through the DOM
instead of screenshots/mouse coordinates.  Uses an isolated bsk scope
("ydive") so it never touches a BrowserSkill session another agent is using.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SCOPE = "ydive"
MAX_FEEDBACK = 6500
_ALLOWED = {"open", "sync", "click", "fill", "select", "read", "extract", "close"}


def split_args(rest: str) -> list[str]:
    """Whitespace-separated tokens, honouring "..." / '...' and \\" escapes."""
    tokens: list[str] = []
    i, n = 0, len(rest)
    while i < n:
        while i < n and rest[i].isspace():
            i += 1
        if i >= n:
            break
        if rest[i] in "\"'":
            q = rest[i]
            i += 1
            buf: list[str] = []
            while i < n and rest[i] != q:
                if rest[i] == "\\" and i + 1 < n:
                    nxt = rest[i + 1]
                    buf.append({"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}.get(nxt, "\\" + nxt))
                    i += 2
                else:
                    buf.append(rest[i])
                    i += 1
            if i < n and rest[i] == q:
                i += 1
            tokens.append("".join(buf))
        else:
            j = i
            while j < n and not rest[j].isspace():
                j += 1
            tokens.append(rest[i:j])
            i = j
    return tokens


def _bsk() -> str:
    cand = os.environ.get("BSK_EXE", "").strip()
    paths = []
    if cand:
        paths.append(cand)
    found = shutil.which("bsk") or shutil.which("bsk.exe")
    if found:
        paths.append(found)
    paths += [
        str(Path.home() / ".local" / "bin" / "bsk.exe"),
        str(Path.home() / "AppData/Local/Microsoft/WinGet/Links/bsk.exe"),
    ]
    for p in paths:
        if p and Path(p).is_file():
            return p
    raise RuntimeError("bsk CLI not found (install BrowserSkill or set BSK_EXE)")


def _env(auto: bool = True) -> dict:
    env = os.environ.copy()
    env["BSK_AUTO_START"] = "1" if auto else "0"
    return env


def _run(args: list[str], timeout: int = 45, auto: bool = True):
    bsk = _bsk()
    flags = 0x08000000 if sys.platform == "win32" else 0  # CREATE_NO_WINDOW
    try:
        p = subprocess.run(
            [bsk, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_env(auto),
            timeout=timeout,
            creationflags=flags,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"bsk {args[0]} timed out after {timeout}s") from None
    return p.returncode, p.stdout.strip(), p.stderr.strip()


def _json_obj(text: str):
    i = text.find("{")
    if i < 0:
        return None
    try:
        return json.loads(text[i:])
    except Exception:
        return None


def _extract_text(obj) -> str:
    """Pull the human/VOM text out of a bsk JSON reply (shape tolerant)."""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        obs = obj.get("observation")
        if isinstance(obs, dict):
            for k in ("text", "vom", "render"):
                v = obs.get(k)
                if isinstance(v, str) and v.strip():
                    return v
        for k in ("vom", "text", "output", "result", "state", "data", "page"):
            v = obj.get(k)
            if isinstance(v, str) and v.strip():
                return v
            if isinstance(v, (dict, list)) and v:
                s = _extract_text(v)
                if s:
                    return s
        strs = [v for v in obj.values() if isinstance(v, str) and len(v) >= 60]
        if strs:
            return max(strs, key=len)
        return json.dumps(obj, ensure_ascii=False)
    if isinstance(obj, list):
        for item in obj:
            s = _extract_text(item)
            if s:
                return s
    return ""


def _check(rc: int, out: str, err: str, label: str) -> None:
    if rc == 0:
        return
    obj = _json_obj(out) or _json_obj(err)
    msg = hint = ""
    if isinstance(obj, dict):
        msg = str(obj.get("message") or obj.get("reason") or "")
        hint = str(obj.get("hint") or "")
    text = (msg or err or out or "bsk failed").strip()
    low = (msg + " " + hint + " " + text).lower()
    extra = ""
    if any(k in low for k in ("no_browser", "no browser", "ensure daemon", "job object", "daemon is running", "daemon start")):
        extra = (
            " （浏览器快通道不可用：确认已打开 Edge/Chrome 且 BrowserSkill 扩展已连接；"
            "可退回 open 网址 + 截图/UIA 点击，或提示用户检查浏览器扩展）"
        )
    if hint and len(text) < 350:
        text = f"{text} ({hint[:180]})"
    raise RuntimeError(f"{label} failed: {text[:420]}{extra}")


def _status_ok() -> bool:
    try:
        rc, _out, _err = _run(["status", "--json"], timeout=4, auto=False)
        return rc == 0
    except Exception:
        return False


def _start_daemon_fallback() -> bool:
    """Try starting the bsk daemon as a child when auto-start was refused."""
    if _status_ok():
        return True
    try:
        bsk = _bsk()
    except Exception:
        return False
    flags = (0x08000000 | 0x00000200) if sys.platform == "win32" else 0
    try:
        subprocess.Popen(
            [bsk, "daemon", "start", "--foreground"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=_env(auto=False),
            creationflags=flags,
            close_fds=True,
        )
    except Exception:
        return False
    for _ in range(8):
        time.sleep(0.5)
        if _status_ok():
            return True
    return False


def _call(args: list[str], label: str, timeout: int = 45):
    rc, out, err = _run(args, timeout=timeout, auto=True)
    if rc != 0 and any(k in ((out or "") + (err or "")).lower() for k in ("ensure daemon", "job object", "no daemon")):
        if _start_daemon_fallback():
            rc, out, err = _run(args, timeout=timeout, auto=False)
    _check(rc, out, err, label)
    obj = _json_obj(out)
    text = _extract_text(obj) if obj is not None else ""
    if not text.strip():
        text = (out or err or "ok").strip()
    if len(text) > MAX_FEEDBACK:
        text = text[:MAX_FEEDBACK] + "\n...[truncated]"
    return f"{label} ok:\n{text}"


def run_web(args: dict, dry_run: bool = False) -> str:
    """Execute one parsed `web` command; returns feedback text for the planner."""
    op = (args.get("op") or "").lower()
    rest = args.get("rest") or ""
    if op not in _ALLOWED:
        raise ValueError(f"unknown web action {op!r}; use open/sync/click/fill/select/read/extract/close")
    tokens = split_args(rest)
    if dry_run:
        return f"dry run: would run web {op}" + (f" {' '.join(tokens)}" if tokens else "")

    if op == "open":
        if not tokens:
            raise ValueError('web open needs a URL: web open "https://..."')
        url = tokens[0]
        if re.match(r"^www\.", url, re.I):
            url = "https://" + url
        if not re.match(r"^https?://", url, re.I):
            raise ValueError('web open needs an http(s) URL, e.g. web open "https://example.com"')
        return _call(
            ["open", url, "--scope", SCOPE, "--json", "--compact", "--max-tokens", "2200"],
            "web open",
            timeout=60,
        )

    if op == "sync":
        return _call(
            ["sync", "--scope", SCOPE, "--json", "--compact", "--max-tokens", "2200"],
            "web sync",
            timeout=30,
        )

    if op == "click":
        if len(tokens) != 1:
            raise ValueError('web click needs one @ref or CSS selector, e.g. web click @e12')
        return _call(["click", tokens[0], "--scope", SCOPE, "--json"], "web click", timeout=30)

    if op == "fill":
        if len(tokens) != 2:
            raise ValueError('web fill needs a target and a value: web fill @e7 "内容"')
        return _call(
            ["fill", tokens[0], "--value", tokens[1], "--scope", SCOPE, "--json"],
            "web fill",
            timeout=30,
        )

    if op == "select":
        if len(tokens) != 2:
            raise ValueError('web select needs a target and a value: web select @e7 "value"')
        return _call(
            ["select", tokens[0], "--value", tokens[1], "--scope", SCOPE, "--json"],
            "web select",
            timeout=30,
        )

    if op == "read":
        cmd = ["read", "--scope", SCOPE, "--json"]
        if len(tokens) == 1:
            cmd = ["read", tokens[0], "--scope", SCOPE, "--json"]
        elif len(tokens) > 1:
            raise ValueError("web read takes at most one @ref or CSS selector")
        return _call(cmd, "web read", timeout=30)

    if op == "extract":
        kind = tokens[0].lower() if tokens else ""
        if kind not in ("discover", "table", "list"):
            raise ValueError("web extract needs discover, table or list: web extract table")
        return _call(["extract", kind, "--scope", SCOPE, "--json"], "web extract", timeout=45)

    if op == "close":
        return _call(["close", "--scope", SCOPE, "--json"], "web close", timeout=20)

    raise ValueError(f"unsupported web action {op!r}")

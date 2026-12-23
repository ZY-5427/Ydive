"""Guarded local shell / code fast lane for the voice kit (v15).

The planner may run one short Windows command line with `shell <command>` so
simple and medium tasks that are deterministic finish in seconds instead of
GUI clicks: generate a Word/Excel/PPT file with the system Python (docx /
openpyxl / pptx are installed), list files, read text, compute something.

Guard rails (keyword-based, not a sandbox):
- delete / wipe / destructive commands and APIs are refused (cmd del/erase/rd/
  rmdir/move/ren, PowerShell Remove-Item/Clear-Content/Format-Volume/...,
  Python os.remove/shutil.rmtree/Path.unlink(), format/diskpart/registry/
  taskkill/shutdown/Defender/firewall/execution-policy changes);
- system and config locations (Windows/System32/Program Files/AppData/
  .zcode/.ssh/registry hives) are refused;
- download helpers (curl/wget/certutil/bitsadmin/iwr) and Invoke-Expression
  are refused;
- runs as one `cmd.exe /c` line, hidden window, cwd = Desktop, 40 s timeout
  (process tree killed), output capped to ~1800 chars, caller counts calls.
Nothing here raises out of run_shell() except ValueError / RuntimeError with
a short message the planner can act on.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

MAX_COMMAND_CHARS = 2000
MAX_OUTPUT_CHARS = 1800
SHELL_TIMEOUT_S = 40.0

# (reason, pattern) — matched case-insensitively against the whole command.
_DENY: list[tuple[str, re.Pattern]] = [
    (
        "deleting or wiping files is not allowed",
        re.compile(
            r"\b(?:del|erase|rd|rmdir|rm|unlink|remove-item|remove-itemproperty|"
            r"clear-content|shred|sdelete|rmtree|os\.remove|os\.unlink|os\.rmdir|"
            r"os\.removedirs|send2trash)\b|\.unlink\s*\(|\.rmdir\s*\(",
            re.I,
        ),
    ),
    (
        "moving or renaming files is not allowed",
        re.compile(r"(?:^|[;&|]\s*)(?:move|ren|rename)\s|\b(?:move-item|rename-item)\b", re.I),
    ),
    ("disk formatting is not allowed", re.compile(r"\b(?:format|diskpart|format-volume|clear-disk|initialize-disk)\b", re.I)),
    (
        "changing system settings is not allowed",
        re.compile(
            r"\breg\s+(?:add|delete|import|restore)\b|\bregedit\b|\bschtasks\b|\bshutdown\b|"
            r"\brestart-computer\b|\bstop-computer\b|\blogoff\b|\btaskkill\b|\bstop-process\b|"
            r"\bos\.kill\b|\bwmic\b|\bicacls\b|\btakeown\b|\bset-mppreference\b|"
            r"\badd-mppreference\b|\bnetsh\b|\bset-executionpolicy\b|\benable-psremoting\b|"
            r"\bnet\s+(?:user|localgroup|share)\b|\bbcdedit\b|\bvssadmin\b|\bwbadmin\b|"
            r"\b(?:sc|sc\.exe)\s+(?:stop|start|config|delete)\b",
            re.I,
        ),
    ),
    (
        "downloading or obfuscated execution is not allowed",
        re.compile(r"\b(?:curl|wget|certutil|bitsadmin|invoke-webrequest|iwr|invoke-expression|iex)\b", re.I),
    ),
    (
        "touching protected system or config folders is not allowed",
        re.compile(
            r"c:\\windows|\\system32\b|c:\\program files|\bappdata\b|\\\.zcode\b|\\\.ssh\b|"
            r"\bhklm\b|\bhkcu\b|system volume information|\$recycle\.bin",
            re.I,
        ),
    ),
]


def check_shell(command: str) -> str | None:
    """Why `command` is refused, or None when it may run."""
    text = command or ""
    low = text.lower()
    # v16: the materials folder / .freefall is off-limits unless the user
    # asked for 资料夹 in this utterance (daemon sets FREEFALL_MATERIALS_OK=1).
    if "资料夹" in text or "资料夾" in text:
        return "the 资料夹 folder is only readable through materials when the user asks for 资料夹"
    if ".freefall" in low:
        allowed = os.environ.get("FREEFALL_MATERIALS_OK") == "1"
        if not allowed or not re.search(r"\.freefall\\materials\b", low):
            return "the .freefall folder is only readable through materials when the user asks for 资料夹"
    for reason, rx in _DENY:
        if rx.search(text):
            return reason
    return None


def _decode(data: bytes) -> str:
    if not data:
        return ""
    for enc in ("utf-8", "gb18030", "cp936"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def run_shell(command: str, dry_run: bool = False, timeout: float = SHELL_TIMEOUT_S) -> str:
    """Run one guarded shell command; return a short feedback string."""
    cmd = " ".join((command or "").split()).strip()
    if not cmd:
        raise ValueError('shell needs a command, e.g. shell python -c "print(1+1)"')
    if len(cmd) > MAX_COMMAND_CHARS:
        raise ValueError(f"shell command too long ({len(cmd)} chars > {MAX_COMMAND_CHARS})")
    if "\n" in cmd or "\r" in cmd:
        raise ValueError("shell takes one line; join commands with ; or &&")
    refusal = check_shell(cmd)
    if refusal:
        raise ValueError(f"shell refused: {refusal}. Nothing was run.")
    if sys.platform != "win32":
        raise RuntimeError("shell is only implemented on Windows")
    if dry_run:
        return f"dry run: would run shell: {cmd[:160]}"
    desktop = Path.home() / "Desktop"
    cwd = str(desktop) if desktop.is_dir() else str(Path.home())
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.Popen(
        f"chcp 65001>nul & {cmd}",
        shell=True,
        executable=os.environ.get("COMSPEC", "cmd.exe"),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        creationflags=creationflags,
    )
    timed_out = False
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                creationflags=creationflags,
            )
        except Exception:
            pass
        try:
            out, err = proc.communicate(timeout=3)
        except Exception:
            out, err = b"", b""
    text = (_decode(out or b"") + "\n" + _decode(err or b"")).strip()
    # drop the chcp artefact some cmd builds print
    text = re.sub(r"(?m)^Active code page:.*$\s*", "", text).strip()
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + "\n… (output truncated)"
    if timed_out:
        return f"shell timed out after {timeout:g}s (process killed): {text[:600] or '(no output)'}"
    code = proc.returncode
    if not text:
        return f"shell exit={code} (no output)"
    return f"shell exit={code}: {text}"

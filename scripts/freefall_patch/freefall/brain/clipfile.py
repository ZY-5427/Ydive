"""Clipboard bridge for the planner (local voice-kit patch).

The `clipboard "file"` command reads a local CSV/TSV/TXT file and puts its text
on the Windows clipboard as Unicode text (CSV rows become tab-separated cells),
so a whole table can be pasted into Prism/Excel with one Ctrl+V instead of the
model typing cells blindly. File contents are NOT sent to the model; only the
path, row/column counts and size appear in feedback.

Windows only; never raises out of element-independent helpers except ValueError /
FileNotFoundError / RuntimeError with a short message the planner can act on.
"""

from __future__ import annotations

import csv
import ctypes
import io
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

MAX_BYTES = 512 * 1024
MAX_CHARS = 1_000_000
_SUFFIXES = (".csv", ".tsv", ".tab", ".txt", ".md", ".json")


def _bases() -> list[Path]:
    home = Path.home()
    return [home / "Desktop", home / "Documents", home / "Downloads", Path.cwd()]


def resolve_file(spec: str) -> Path:
    raw = (spec or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError('clipboard needs a file path, e.g. clipboard "data.csv"')
    if any(ch in raw for ch in ("\x00", "\n", "\r")):
        raise ValueError(
            "clipboard path contains a line break (write Windows paths with forward slashes, "
            "or just the file name like data.csv)"
        )
    expanded = os.path.expandvars(os.path.expanduser(raw))
    p = Path(expanded)
    candidates = [p] if p.is_absolute() else [b / p for b in _bases()]
    for c in candidates:
        if c.is_file():
            return c
    # Case-insensitive and extension-optional lookup (voice often says "data").
    name = p.name.lower()
    names = [name] + ([name + suf for suf in _SUFFIXES] if "." not in name else [])
    dirs = [p.parent] if p.is_absolute() else [b / p.parent for b in _bases()]
    for d in dirs:
        if not d.is_dir():
            continue
        try:
            entries = sorted(d.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True)
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_file() and e.name.lower() in names:
                    return e
            except OSError:
                continue
    raise FileNotFoundError(
        f'file not found: "{raw}" (looked in Desktop/Documents/Downloads)'
    )


def read_table(path: Path) -> tuple[str, int, int, int]:
    suffix = path.suffix.lower()
    if suffix not in _SUFFIXES:
        raise ValueError(
            f"unsupported file type {suffix or '(none)'} for {path.name}; "
            "use csv, tsv, txt, md or json (in Excel use 另存为 CSV first)"
        )
    size = path.stat().st_size
    if size <= 0:
        raise ValueError(f'file is empty: "{path.name}"')
    if size > MAX_BYTES:
        raise ValueError(
            f'file too large ({size} bytes > {MAX_BYTES}): "{path.name}"; use a smaller file'
        )
    data = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        text = data.decode("utf-8", "replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if suffix == ".csv":
        rows = []
        for row in csv.reader(io.StringIO(text)):
            rows.append("\t".join(c.replace("\t", " ").replace("\n", " ") for c in row))
        text = "\n".join(rows)
    else:
        text = text.rstrip("\n")
    if not text.strip():
        raise ValueError(f'file has no text: "{path.name}"')
    if len(text) > MAX_CHARS:
        raise ValueError(
            f'too much text ({len(text)} chars > {MAX_CHARS}): "{path.name}"'
        )
    n_rows = text.count("\n") + 1
    n_cols = max((len(line.split("\t")) for line in text.split("\n")[:200]), default=1)
    return text, len(text), n_rows, n_cols


def set_clipboard_text(text: str) -> None:
    if sys.platform != "win32":
        raise RuntimeError("clipboard is only implemented on Windows")
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.CloseClipboard.restype = wintypes.BOOL
    GMEM_MOVEABLE = 0x0002
    CF_UNICODETEXT = 13
    opened = False
    for _ in range(20):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        raise RuntimeError("clipboard is busy (another app holds it); try again")
    try:
        if not user32.EmptyClipboard():
            raise RuntimeError("EmptyClipboard failed")
        payload = (text.replace("\r\n", "\n").replace("\r", "\n") + "\x00").encode("utf-16-le")
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(payload))
        if not h:
            raise RuntimeError("GlobalAlloc failed")
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            kernel32.GlobalFree(h)
            raise RuntimeError("GlobalLock failed")
        ctypes.memmove(ptr, payload, len(payload))
        kernel32.GlobalUnlock(h)
        if not user32.SetClipboardData(CF_UNICODETEXT, h):
            err = ctypes.get_last_error()
            kernel32.GlobalFree(h)
            raise RuntimeError(f"SetClipboardData failed (winerr {err})")
        # On success the clipboard owns `h`; do not free it.
    finally:
        user32.CloseClipboard()


def put_file_on_clipboard(spec: str, dry_run: bool = False) -> str:
    path = resolve_file(spec)
    text, chars, rows, cols = read_table(path)
    if dry_run:
        return (
            f'dry run: would put {chars} chars ({rows} rows x {cols} cols) '
            f'from "{path.name}" on the clipboard'
        )
    set_clipboard_text(text)
    return (
        f'clipboard ready: {chars} chars ({rows} rows x {cols} cols) from "{path.name}" (TSV). '
        "Next: click the target table's first cell, wait 300, press ctrl+v, wait 800, "
        "then check the screenshot for the pasted values."
    )


def get_clipboard_text() -> str | None:
    """Current clipboard Unicode text, or None when the clipboard holds no text
    (or cannot be opened). Used by the long-text `type` paste path to put the
    user's own clipboard text back after Ctrl+V."""
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.CloseClipboard.restype = wintypes.BOOL
    CF_UNICODETEXT = 13
    opened = False
    for _ in range(10):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return None
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        ptr = kernel32.GlobalLock(h)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(h)
    except Exception:
        return None
    finally:
        user32.CloseClipboard()

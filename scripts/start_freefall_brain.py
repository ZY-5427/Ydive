"""Start Freefall's local brain (ws://127.0.0.1:8765) with the DeepSeek key.

Checks whether a brain is already answering first; if not, starts the bundled
Python `-m freefall.cli serve` detached, with DEEPSEEK_API_KEY read from the
local deepseek-search-mcp config (same source as run_freefall_mcp.py).
"""

from __future__ import annotations

import json
import os
import pathlib
import socket
import subprocess
import sys
import time

KEY_CONFIG = pathlib.Path.home() / ".zcode" / "tools" / "deepseek-search-mcp" / "config.json"
FREEFALL_PYTHON = pathlib.Path(r"C:\Program Files\Freefall\brain\python\python.exe")
CONTROL = pathlib.Path.home() / ".freefall" / "control-8765.json"
LOG = pathlib.Path.home() / ".freefall" / "brain-serve.log"


def brain_alive() -> bool:
    try:
        ctl = json.loads(CONTROL.read_text(encoding="utf-8"))
        with socket.create_connection(("127.0.0.1", int(ctl["port"])), timeout=1):
            return True
    except (OSError, ValueError, KeyError, TypeError):
        return False


def main() -> int:
    if brain_alive():
        print("Freefall brain already running on ws://127.0.0.1:8765")
        return 0
    try:
        key = json.loads(KEY_CONFIG.read_text(encoding="utf-8-sig")).get("api_key", "")
    except (OSError, ValueError):
        key = ""
    env = os.environ.copy()
    if key and not env.get("DEEPSEEK_API_KEY"):
        env["DEEPSEEK_API_KEY"] = key
    LOG.parent.mkdir(parents=True, exist_ok=True)
    log = open(LOG, "ab", buffering=0)
    flags = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED | NEW_GROUP | NO_WINDOW
    subprocess.Popen(
        [str(FREEFALL_PYTHON), "-I", "-B", "-u", "-m", "freefall.cli", "serve"],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log,
        stderr=log,
        creationflags=flags,
        close_fds=True,
    )
    for _ in range(30):
        time.sleep(1)
        if brain_alive():
            print("Freefall brain started on ws://127.0.0.1:8765 (log:", LOG, ")")
            return 0
    print("Freefall brain did not come up; see", LOG, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

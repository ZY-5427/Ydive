"""Stdio launcher for Freefall's MCP server, used by ZCode.

Freefall reads its DeepSeek key from the DEEPSEEK_API_KEY environment variable.
The key already lives in the local deepseek-search-mcp config, so this wrapper
reads it there at startup (no second copy on disk) and runs Freefall's bundled
Python with `-m freefall.cli mcp`, inheriting ZCode's stdio pipes.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess

KEY_CONFIG = pathlib.Path.home() / ".zcode" / "tools" / "deepseek-search-mcp" / "config.json"
FREEFALL_PYTHON = pathlib.Path(r"C:\Program Files\Freefall\brain\python\python.exe")


def main() -> int:
    env = os.environ.copy()
    try:
        key = json.loads(KEY_CONFIG.read_text(encoding="utf-8-sig")).get("api_key", "")
    except (OSError, ValueError):
        key = ""
    if key and not env.get("DEEPSEEK_API_KEY"):
        env["DEEPSEEK_API_KEY"] = key
    return subprocess.call(
        [str(FREEFALL_PYTHON), "-I", "-B", "-m", "freefall.cli", "mcp"],
        env=env,
    )


if __name__ == "__main__":
    raise SystemExit(main())

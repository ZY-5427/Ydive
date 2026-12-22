"""Run Freefall from the local patched copy (inspect zoom crops carry a 0-1000 grid overlay)."""
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE / "freefall_patch"))

from freefall.cli import main

if __name__ == "__main__":
    raise SystemExit(main())

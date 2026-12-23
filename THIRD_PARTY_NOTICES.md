# Third-party notices

This repository bundles or adapts the following third-party works. Their
original license texts are included under `LICENSES/`.

## Freefall 0.3.0

- Upstream: <https://github.com/walidboulanouar/freefall>
- License: MIT (see `LICENSES/Freefall-MIT.txt`)
- Copyright (c) 2026 Freefall contributors
- Local modifications: `scripts/freefall_patch/freefall/` is a copy of the
  Freefall 0.3.0 Python package with local patches:
  - `brain/zoomgrid.py` + `brain/loop.py`: `inspect` zoom crops carry a
    labelled 0–1000 coordinate grid overlay;
  - `brain/loop.py`: an empty planner reply no longer ends the task; it
    returns feedback and lets the planner retry;
  - `brain/uia_win.py` + `brain/loop.py` + `brain/prompt.py`: Windows UI
    Automation element list for the foreground window, taskbar/tray and
    visible popup menus (`#32768` etc.), with 0–1000 grid centres;
  - `brain/clipfile.py` + `commands.py` + `brain/loop.py`: local `clipboard`
    command that loads a CSV/TSV/TXT table file onto the Windows clipboard
    as TSV so it can be pasted in one Ctrl+V;
  - `commands.py` / `act/executor.py` / `brain/loop.py` / `brain/prompt.py`: `double #N`
    element double-click, single-open anti-repeat rules, cursor crosshair ring drawn
    on the planner JPEG copy (`_frame_with_cursor_badge`), batching prompts;
  - `act/windows.py`: smooth cursor interpolation on `mouse_move` and click ripple
    overlays (excluded from screen capture via `WDA_EXCLUDEFROMCAPTURE`);
  - `brain/uia_win.py`, `brain/prompt.py`, `brain/loop.py`, `config.py`: faster settle
    timeouts, prompt size limits, adaptive thinking-effort plumbing.
- The Freefall Windows MSI is **not** included. Download it from the upstream
  Releases page: <https://github.com/walidboulanouar/freefall/releases>.

## uiautomation

- Upstream: <https://github.com/yinkaisheng/Python-UIAutomation-for-Windows>
- License: Apache-2.0 (see `LICENSES/uiautomation-Apache-2.0.txt`)
- Vendored unmodified in `scripts/freefall_patch/_vendor/uiautomation/`
  (version 2.0.29).

## comtypes

- Upstream: <https://github.com/comtypes/comtypes>
- License: MIT (see `LICENSES/comtypes-MIT.txt`)
- Vendored unmodified in `scripts/freefall_patch/_vendor/comtypes/`
  (version 1.5.0, including generated modules under `comtypes/gen/`).

## OpenUltron (design inspiration)

- Upstream: <https://github.com/codeWithNitish01/OpenUltron>
- License: Apache-2.0 (see `LICENSES/OpenUltron-Apache-2.0.txt`)
- The Windows UI Automation element-list approach in `brain/uia_win.py`
  (read named UIA controls, click by their exact bounding-rectangle centre,
  keep vision as fallback for unnamed icons) was inspired by OpenUltron's
  Pilot mode. No OpenUltron source files are bundled.

## sherpa-onnx & CAM++ speaker model

- Upstream: <https://github.com/k2-fsa/sherpa-onnx> (Apache-2.0, see
  `LICENSES/sherpa-onnx-Apache-2.0.txt`)
- Speaker verification (`scripts/speaker_lock.py`) uses `sherpa-onnx` at runtime
  (not vendored in this repository) to run the CAM++ ONNX speaker embedding model
  `3dspeaker_speech_campplus_sv_zh-cn_16k-common.onnx` (3D-Speaker / ModelScope
  Alibaba iic, Apache-2.0). The model binary (~28 MB) is downloaded on first use
  from the sherpa-onnx GitHub Releases page, or can be placed manually at
  `~/.zcode/tools/freefall-voice/models/campplus_zh_cn.onnx`.
- All voiceprint computation runs locally on CPU; embeddings stay on the local
  machine and are never uploaded to this project or to the LLM planner.

# Changelog

## v10 (2026-12-22)

- UIA element list now also collects visible popup windows of the foreground
  process: Win32 menus (`#32768`), ComboBox drop-downs, owned dialogs and
  tool-window palettes (up to 4 windows / 60 items, skipping disabled parents,
  tooltip/IME noise and DWM-cloaked windows). Verified with GraphPad Prism:
  opening `文件(F)` exposes `menuitem "保存(S) Ctrl+S"`, `"导入(I)..."`,
  `"导出(E)... Ctrl+Shift+E"`, etc. with grid coordinates.
- New planner command `clipboard "file"`: reads a local CSV/TSV/TXT file from
  Desktop / Documents / Downloads / cwd (case-insensitive, extension optional),
  converts CSV to TSV, decodes UTF-8-BOM/UTF-8/GB18030, and puts the text on the
  Windows clipboard as Unicode text (limit 512 KB / 1M chars). Dry-run never
  modifies the clipboard. Feedback explains the next step: click the first
  target cell → `wait 300` → `press ctrl+v` → `wait 800` → verify screenshot.
- Prompt hint for clipboard-based table entry; capsule progress text for
  `clipboard`; selftest assertions extended.

## v9 (2026-12-22)

- Windows UI Automation element list for the planner: each turn reads the
  foreground window + taskbar/tray (including the open hidden-icons overflow)
  and injects `#N role "name" @x,y` lines (centre on the 0–1000 grid) into the
  `Elements` section. Text controls are listed as `text` for reading only;
  unnamed icons still fall back to `inspect` zoom grids.
- Vendored `uiautomation` (Apache-2.0) and `comtypes` (MIT) under
  `freefall_patch/_vendor/` so Freefall's bundled isolated Python can use them.
- Prompt header notes “click a listed control at its @x,y”.

## v8 (2026-12-22)

- `max_tokens` raised to 32000 for DeepSeek planning.
- Empty planner replies no longer abort the task; they produce feedback and a
  retry turn.
- Memory rule for closing windows/browsers when shortcuts are denied.
- Keyboard-first with mouse fallback rule.

## v7 (2026-12-22)

- Configurable DeepSeek thinking effort (`FREEFALL_DEEPSEEK_EFFORT`, default
  medium).
- Recent task memory: last 20 completed/stopped tasks injected into the prompt.
- Mouse takeover pause threshold raised to 400 px movement.
- Additional memory rules (closing windows, keyboard-first fallback, browser
  new-tab flow, fuzzy ASR matching, existing taskbar windows).

## v6 (2026-12-21)

- ASR VAD silence default raised to 5000 ms so multi-command speech is not cut
  off mid-sentence.

## v5–v2 (2026-12-21)

- Windows voice preset kit: configurable models/keys, capsule settings panel,
  voice-added memory rules, capsule auto-collapse and screenshot exclusion
  (`WDA_EXCLUDEFROMCAPTURE`), proxy bypass for `api.deepseek.com`, adaptive
  capsule positioning on any display/DPI, double-tap Right Ctrl to cancel.

## v1 (2026-12-20)

- Initial Windows voice kit: hold Right Ctrl → Volcengine streaming ASR →
  Freefall full-screen agent → bottom capsule HUD; inspect zoom-grid overlay
  patch; selftest; startup shortcut.

# Changelog

## v20 — Revision 5: Universal Swatch Magnet, Tab Lifecycle Safety & Loop Stability (2026-12-25 noon)

- **Universal colour-swatch magnet & target-colour HSV parsing (`brain/colour_assist.py`)**:
  - Fixed target-colour parsing so instructions containing both current and target colours (e.g. "红色的正方形改回蓝色") extract the post-verb target colour ("blue"), never the object's existing colour. Supports dark/bright/light modifiers (深红/深蓝/浅蓝/标准红...) and full colour family via HSV hue/saturation/value (robust to warm display colour casts).
  - Universal palette-grid detector finds >=5 evenly-spaced swatch rows in ANY app (Office, WPS, Paint, design tools) and magnet-snaps a click near/inside the palette to the exact target swatch centre pixel. Feedback `COLOUR SWATCH LOCATOR` and magnet target share the exact same geometry.

- **Browser new-tab lifecycle & Ctrl+W close-tab safety (`brain/tab_tracker.py`, `brain/browser_rules.py`)**:
  - Detects background new-tab opens by comparing read-only UIA browser tab snapshots (instead of relying on page pixels changing, which never happens for background tabs), auto-activates the newly opened / audio-playing tab, aborts the rest of the same batch so `ctrl+tab` cannot switch away, and blocks repeat clicks on the same link.
  - Hard limits on repeated `ctrl+t` and repeated URL typing within one task (reuses existing open target tab instead of opening endless duplicate tabs).
  - User-requested tab close ("关掉这个标签页", "把重复的视频关掉"): Ctrl+W / Ctrl+F4 are whitelisted in `gate.py` ONLY when the user's latest instruction explicitly asks to close a tab (Alt+F4 whole-window close and Ctrl+Q quit remain hard-blocked), and pure tab-close tasks execute deterministically locally (keeping one copy of duplicate videos and never closing the last tab / whole browser). Conflicting old task text in `merge_task` / `followup_task` is demoted to background context so "不用新建标签" overrides earlier "新建一个标签页".

- **Stream crash & self-interruption fixes**:
  - Fixed `AttributeError: 'Rejected' object has no attribute 'verb'` crash in stream `handle()`: malformed lines are skipped individually without aborting the batch, and `<br>`/`</br>` tags are normalized to newlines in `commands.py`.
  - Fixed self-triggered `brain.interrupt`: `_force_foreground` / `focus_explorer` Alt-unlock tap, tab-switch keys and Ctrl+W now use `SendInput` with `OUR_TAG` (40-byte `INPUT` via `act.windows`) so the input monitor recognizes them as our own input. `interrupt_win.py` ignores mouse-move jitter (<130 px displacement within 1.2 s).

## v20 — Revision 4: Precision Colour Grounding, Self-Correction & Taskbar Safety (2026-12-25)

- **Crosshair-anchored relative offset aiming & pixel colour self-check (`brain/colour_assist.py`)**:
  - For colour / fill / switch tasks, a fast pure-PIL local pixel pass reads the exact RGB colour directly under the mouse crosshair, picks up nearby Windows hover tooltip labels from `Elements` (e.g. `text "橙色"`), and locates the exact grid centres of the requested colour swatches — reporting exact `(dx, dy)` offsets from the crosshair so the model never confuses dark red / standard bright red / orange.
  - Reduced crosshair auto-snap radius from ~23 px to ≤6 px so clicks aimed at neighbouring swatches are never pulled back to the old cursor position.
  - Colour/fill/switch/directional visual tasks now auto-select `low` thinking in `auto` mode (instead of disabling thinking on small colour swatches). Default `max_turns` raised to 16 so self-correction loops have budget to finish.

- **Real self-check & self-correction loop (no more `stuck` suicide)**:
  - `_repeats` only counts mutating lines (pure `inspect`/`settle` turns never poison the repeat streak). Repeated failed clicks no longer abort the run as `stuck`: the system auto-attaches a zoomed crop centred on the last click landing spot (with grid ruler + cyan crosshair ring) and instructs the model to compute a relative offset or switch strategy (`press #N`, different menu path).
  - `done` self-check: refuses `done` (up to 2 times) while a colour palette / dropdown popup is still open (meaning the swatch click missed), and for app-open/switch tasks verifies the foreground window is actually the requested app (refocusing it automatically if a wrong window like an Explorer folder came to front).
  - Zoom crops draw the cyan crosshair ring and report full-screen 0–1000 grid bounds (`meta["grid_label"]`) instead of confusing screenshot pixel bounds.

- **Taskbar raw-click hard guard & exact window switching**:
  - Raw `click X Y` on the taskbar is intercepted in code (taskbar icons are only ~17 grid units apart, so model coordinate guesses hit adjacent icons — e.g. clicking a C-drive folder icon instead of PowerPoint).
  - Requests like "打开任务栏的 PPT / 把某应用调到最前" are handled by direct Win32 `focus_window` (`window "PPT"` / `window "演示文稿"` — added Chinese PowerPoint aliases and minimized-window restore), zero mouse icon hunting. Non-switch taskbar clicks snap to exact UIA `press #N` buttons from `Elements` or are refused with the exact list of taskbar button positions.
  - Added `taskbar_blind_refused` to batch `benign_skip` so a follow-up `press #N` in the same reply is not skipped.

- **Microphone auto-unmute guard**:
  - Pressing Right Ctrl to talk now checks Windows default capture endpoint mute state via Core Audio COM (`ensure_mic_unmuted`) and automatically un-mutes it if muted (e.g. by `Win+Alt+K` or laptop Fn-mic key), preventing silent zero-filled recordings and "没听清" loops. Fixed `CoInitializeEx` error handling for COM-initialized threads.

- **Installer hardening (`scripts/install_new_pc.ps1`)**:
  - Verifies the target system Python has `tkinter` before creating shortcuts (preventing silent headless runs if Freefall's embedded Python were chosen), and automatically launches the voice daemon in the background after installation when not already running.

## v20 — Revision 3: Mouse-First Visual Grounding & Stability (2026-12-24 late night)

- **Core principle: Mouse & Vision first, command line only for simple actions**:
  - Removed promotion of Office COM scripts in the planner prompt (`office` tool verbs from local automation are not advertised for normal GUI tasks). Default interaction is direct mouse & keyboard on the real UI (click, right-click context menus, dropdown items, colour swatches), observing the latest screenshot after every UI change.
  - Simple local commands remain: `open` (apps/URLs/folders), `window` (focus already-open windows via Win32), `close` (with save-prompt user confirmation), and simple file read/write shell.

- **Removed self-defeating click guards that blocked normal mouse behaviour**:
  - Completely removed cross-turn "same-spot click ban" and corrected stuck-detection so lines skipped by guards never count toward the stuck-repeat streak (previously prevented retrying missed colour swatches and killed tasks as `stuck`).
  - Separated left-click vs right-click tracking (`_click_sig` includes mouse button; right-click context menus never blocked by left-click history). `ineffective_click` guard only triggers after 3 consecutive identical no-change clicks.
  - Removed the buggy taskbar-click guard that matched system prompt text and blocked normal clicks.
  - Pure observation/completion lines (`inspect`, `settle`, `say`, `done`) are NEVER blocked by batch failure barriers or parse-time rejections — the planner can always zoom & look to recover.

- **Universal menu / colour-palette & small-target rules**:
  - Core prompt teaches real GUI menu flow: `menuitem "填充 红色"` only shows the last-used colour (palette not open yet); click the dropdown label part to open palette, STOP that turn, read the next screenshot of swatches, click the target swatch, verify colour change before `done`. Never press `escape` to close a palette just opened (backed by an 8s Escape-after-palette guard in `loop.py`).

- **Universal focus-tracked keyboard safety & fuzzy window matching (`focus_track.py`)**:
  - Tracks the expected target window after `open`/`window`; before `type`/`Return` verifies focus is on that target (or browser class), auto-restores focus if it wandered, and REFUSES blind keyboard input into wrong apps (e.g. chat boxes) if target cannot be focused.
  - Focuses browser address bar first when typing in a browser with no text field focused (prevents site hotkey triggers).
  - Universal token-based fuzzy window matching strips filler words & drive prefixes (`C盘`, `我的`, `任务栏`) so spoken descriptions like "任务栏的C盘植物大战僵尸" match the existing open folder/app window instead of opening a new C:\ window.

- **Foreground display by default (core behaviour)**:
  - Universal foreground bringer in `shell_open` for .lnk/.exe/UWP apps & URLs with `GetForegroundWindow()` verification; prompt rule: always bring results to front unless user explicitly asks for background operation.

- **Save-prompt user consent (`close_save.py`)**:
  - Closing document apps (Office/WPS/Notepad) uses graceful WM_CLOSE. If a "是否保存" dialog appears, NEVER auto-clicks Save/Don't Save — pauses run (`status: asked`) and asks user. User's spoken reply 保存/是 or 不保存/否 is handled locally via UIA button click (0 model latency).

- **UI & install polish carried forward**:
  - Panel overflow fixed (all settings/history frames uniformly `SETTINGS_W = 440`); compact main card `400x142`; draggable grip bar between 设置 and 取消 with resolution/DPI-proportional position memory in `hud_state.json`.
  - Default dialog mode = hold Right Ctrl (`ptt`); live API thinking-effort auto-probe (`effort_probe.py`) shows only supported levels per endpoint; protocol field editable for custom endpoints.

## v20 — Revision 2 (2026-12-24 night)

- **Thinking effort per provider + live API capability auto-detection (`effort_probe.py`)**:
  - Planner thinking is now configurable per level: DeepSeek official offers 关(off) / 低(low) / 中(medium) / 高(high) / 超高(xhigh) / 极致(max) (all verified HTTP 200 on DeepSeek API), plus 自动 (adaptive).
  - **Auto-adapts to ANY third-party API**: a background probe measures which levels the user's endpoint actually accepts and shows ONLY supported buttons (API supports only low & high -> shows ONLY 低 and 高; API forbids disabling thinking -> hides 关/自动; model rejects thinking params entirely -> hides all effort buttons and omits thinking fields at runtime via `FREEFALL_THINK_NONE_PARAM=1`).
  - "重新检测接口" re-probes anytime; results cached locally in `~/.freefall/effort_caps.json` (no API keys cached).

- **Fully custom model endpoint configuration**:
  - Protocol field is now an **editable text box** next to a "选预设 ▾" cycle button; users can type any protocol (e.g. `openai-compatible`, `deepseek`, `doubao-ark`, `anthropic`, `gemini` or Chinese aliases `豆包` / `自定义` / `火山方舟`) and fill custom base_url, model name and API key.

- **Settings panel overflow fixed**:
  - All settings/history panel frames now consistently use `SETTINGS_W = 440` (18px symmetric margins) matching option card coordinates; model settings panel height 520 so dynamic effort grids never overlap bottom buttons.

- **Draggable grip bar & remembered position (resolution/DPI adaptive)**:
  - Thick rounded grip bar between 设置 and 取消; hover shows `fleur` cursor, drag with left button moves the HUD; 停止/继续 moved into header to keep centre clear.
  - Position persisted as work-area fraction in `~/.freefall/hud_state.json` (`pos_frac`), restoring across restarts and adapting proportionally to new resolutions/DPI, always clamped inside screen.

- **Anti-loop & navigation**:
  - `Ctrl+R` / `F5` allowed at most once per task unless user asked to refresh (stops `refresh -> scroll -> inspect` loops); suppressed refreshes are benign batch skips.
  - `waitfor` also scans visible browser windows (`Chrome_WidgetWin_1`) via UIA when foreground is not the browser (e.g. right after background `open` of a URL).

## v20 — Final Revision (2026-12-24 evening)

- **Default dialog mode -> Hold-to-talk (`ptt`)**:
  - Fresh installs and missing/corrupt config default to `ptt` (hold Right Ctrl to talk, release to execute).
  - Users can switch to double-tap wake-word hands-free (`小艺` continuous) anytime in Settings -> 对话模式; choice persists.
  - PTT settings card label updated to 「按住说话 · 长按右 Ctrl（默认）」.

- **Speed overhaul: macro batching + local cerebellum primitives**:
  - New planner primitives `settle [ms]` (returns as soon as screen pixels stay quiet ~130ms instead of blind sleeps) and
    `waitfor "文字" [ms]` (polls local UIA controls until target text appears; on timeout skips remaining batch lines).
  - Prompt rewritten for compact multi-step batching (up to 12–16 lines per turn, no intermediate `say` progress spam).
  - Adaptive thinking fixed: simple commands run with `thinking` disabled (`off`); only genuinely complex form/data tasks use `low`
    (previous bug forced `medium` when `thinking: true`). Default config `max_tokens` tightened 32000 -> 16000.
  - Same-batch failure barrier: a failed/denied/timed-out step skips remaining mutating lines in that reply, then replans from a
    fresh screenshot — without killing the whole task on a single missed click. Benign guard-skips (unrequested maximize, duplicate
    `open`) no longer abort the batch's trailing `done`. Early bail-out after 3 consecutive zero-command turns.
  - New `freefall/brain/dsml.py`: streaming converter for DeepSeek `<｜｜DSML｜｜>` tool XML and OpenAI `tool_calls` deltas,
    eliminating empty `commands: 0` turns.

- **Never maximize/fullscreen unless explicitly asked**:
  - Prompt + personal memory rules + hard execution guard (`maximize`, `fullscreen`, `win+up` all blocked unless the user's
    current instruction asks for 最大化/全屏/铺满; `不要最大化` and `退出全屏` excluded).

- **Drive / This PC local instant open & strict window matching**:
  - Local instant `open` now recognizes 我的C盘 / 此电脑的C盘 / 本地磁盘 (C:) / 小电脑, strips trailing punctuation, and maps
    drive windows strictly by root title (`本地磁盘 (C:)`, `系统 (C:)`, `C:`) — no longer misidentifies unrelated folder windows
    whose title contains a `C:\` path.
  - Fixed drive-path targets `open "C:\"` being rejected as URL scheme or unterminated quote, and Windows non-ASCII URLs
    (e.g. Baidu/Bilibili search URLs with Chinese keywords) now get percent-encoded before ShellExecute.

- **Search & typing anti-duplication**:
  - Site-specific search routes to direct search URLs (`search.bilibili.com/all?keyword=`, `baidu.com/s?wd=`); unified conflicting
    memory/hint instructions (removed Ctrl+L vs URL conflict and taskbar-icon vs `open` conflict); prompt rule bloat cut, task
    history window reduced 20 -> 5.
  - Duplicate identical `type` within 20s skipped (live mode); `Ctrl+A` select-all scoped strictly to `type #N` element fields
    so plain desktop typing never selects desktop icons. `unverified` status false-positives with local decider fixed.

- **UI & packaging polish**:
  - Compact collapsed HUD card `400x142` (expanded history & settings pages keep 440px layout), bottom buttons realigned.
  - Unified `ydive.ico` used by system tray and desktop shortcut (loaded via `LoadImageW`); `install_new_pc.ps1` copies `ydive.ico`,
    sets shortcut icon, installs `numpy` for speaker lock, and updates final startup instructions.

## v20 (2026-12-24, earlier batch)

- **Desktop-app experience: system tray, desktop shortcut & toggleable auto-start**:
  - New zero-dependency `tray_app.py` (pure Win32): persistent tray icon while running in the
    background (left-click opens Settings; right-click menu has Open Settings, Wake Voice,
    Auto-start checkbox, and "彻底退出 Ydive").
  - "彻底退出" really terminates the whole process: releases inputs, stops recording/tasks,
    removes tray icon, unhooks keyboard/mouse hooks and calls `os._exit(0)` (stray WM_QUIT
    resilience does NOT swallow intentional tray quit; includes a 4s watchdog).
  - Desktop shortcut `Ydive 语音助手.lnk` created on Desktop: launching it when already running
    signals named event `Local\YdiveVoiceWake` so the existing instance pops Settings and the
    second process exits (never two daemons).
  - Auto-start toggle via HKCU `Run\YdiveVoice` (no admin); synced between Settings main page
    ("开机自启动" card) and tray menu. Legacy Startup-folder shortcut retired to Recycle Bin to
    prevent double launch. Installer creates the desktop shortcut and Run-key entry (`-NoAutoStart` to skip).

- **Instant native open with forced foreground + zero duplicate windows**:
  - `open "此电脑"` opens native This PC (`shell:MyComputerFolder`, drives view) and brings its
    window to the FOREGROUND (`AttachThreadInput` + Alt-tap unlock); if already open, it switches
    to the existing window instead of opening another one.
  - All local `open` targets (folders, Notepad, browsers, singleton apps) now bring the resulting
    window to the front, so apps never merely flash on the taskbar behind the current window.
  - Singleton apps (Edge/Chrome/Firefox, WeChat, Notepad, Calculator, Task Manager, Explorer) focus
    their existing window instead of spawning duplicates on repeated `open`.
  - Fixed target resolution: App Paths registry lookup (Edge/Office no longer fail with rc=2),
    WindowsApps/PATH lookup, and Start-Menu shortcut search now EXCLUDES `Startup` folders and
    debug/uninstall links (previously "open Edge" matched `wa-edge-debug.lnk` in Startup).
  - `Win+E` is rewritten to focus the existing Explorer window if already pressed within the same
    task (Win+E on Windows 11 opens Home and spawns a new window on every press).
  - UIA element scan capped at 2.0s with a cross-thread lock; screenshot is refreshed after any
    slow UIA scan so the model never plans on a 5-7s stale frame. Current foreground window title
    is added to each turn's context.
  - Duplicate `open` in the same task focuses the already-open window instead of only denying.
- **Wake-word mode responsiveness**:
  - Endpoint pause shortened from 1.5s to **1.0s**; homophone variants include `小叶`; result
    card stays visible 3s before returning to the listening prompt; local `open` failures report
    a clear error toast.


## v19 (2026-12-23)

- **Wake-word gating on hands-free continuous dialog (`小艺` by default, customizable)**:
  - Two dialog modes only in Settings -> 对话模式: ① Continuous hands-free (requires wake word at
    the start of each command; executes after a 1.5 s pause); ② Classic hold-to-talk.
  - Speech without the wake word is completely ignored (never shown on HUD, never sent to the
    planner, never triggers early actions, and never pauses a running task via energy/partial barge-in).
  - Saying `小艺，退下吧` closes voice mode, while `小艺，帮我退出去` runs normal window close logic.
    Bare wake word grants a one-shot 6 s follow-up window. Double-tap RCtrl still force-closes anytime.
  - Custom wake word via `~/.freefall/dialog_mode.json` (`"wake_word"`, hot-reloaded, git-ignored).
  - Robust mic wake: stale recorder handles released before wake + 3 s watchdog on `Recorder.start()`.
- **Visual self-judgment built into core prompt & clean default memory template**:
  - Core `prompt.py` now instructs the planner on every turn to verify what is ACTUALLY on the screen
    (foreground app, taskbar visibility under fullscreen apps, real icon positions) and prefer `open` /
    `window` / Start-menu over blindly clicking remembered positions.
  - `config/voice_memory.example.md` reset to a clean commented template (no personal habits bundled);
    core reasoning works out of the box with zero personal rules. Installer never overwrites user memory.

- **Instant native window maximize & anti-Snap / F11 guards**:
  - New `maximize "window"` / `restore "window"` / `fullscreen` fast commands use Win32
    `ShowWindow` in milliseconds (no keyboard needed, no Windows 11 Snap half-screen
    cycling caused by repeated Win+Up, no F11 immersive fullscreen confusion).
  - Local hard guards rewrite `press win+up` to `maximize "current"` and block F11
    presses repeated within 20 s, with prompt & example memory rules updated.
  - Fixed sticky Alt key (30 s lockup) after foreground-switch unlock by using proper
    LAlt scan codes and tightening modifier auto-release timeout to 5 s.

- **Dual dialog modes (Settings -> first card "对话模式")**:
  - Mode 1 (default): **double-tap Right Ctrl wake continuous listening** — single tap pauses/resumes, double-tap closes (or say "退下吧").
  - Mode 2: **classic hold-to-talk** — press and hold Right Ctrl to talk, release to transcribe & run (never listens when not pressed); holding Ctrl during a running task pauses the task immediately for voice interruption/steering; a quick tap (<0.35 s) pauses/resumes and a double-tap closes. Accidental tiny recordings from taps/double-taps are silently discarded without a "too short" beep.
  - Choice persists to `~/.freefall/dialog_mode.json` across restarts (git-ignored). Settings panel background opacity raised to 0.95 and cards unified.

- **Resolution-independent instant window close (`close "窗口名"`)**:
  - Sends `WM_CLOSE` directly to the target top-level window — the exact message
    Windows generates for the top-right X button — in milliseconds, with no cursor
    travel, no pixel guessing, no taskbar right-click detours, and no shortcut
    `press denied` rejections. Adaptive polling verifies the window closed.
  - User memory and prompt rules updated to prefer `close` for closing windows.
- **Crosshair = cursor tip hotspot**: planner crosshair ring now draws a solid
  center dot at the exact cursor hotspot, and clicks near the crosshair snap to
  its exact pixel (snap radius proportional to frame width).
- **Hard anti-spam guard**: ignores ring.changes (immune to videos/animations);
  max 1 click per coarse cell per turn and max 2 clicks per screen area over a
  10 s window, with scale-relative tolerances for multi-monitor/resolution changes.

- **Hands-free continuous listening (V17)**:
  - Double-tap Right Ctrl wakes continuous listening (no hold-to-talk needed);
    single tap pauses/resumes, double-tap again cancels & closes the capsule.
  - Fixed Volcengine streaming ASR stall (`volc_asr.py`): total `try_recv_text`
    timeout, non-blocking ping/pong handling, and cross-call frame buffer so
    WebSocket ping frames no longer trigger a ~23 s `audio_input_timeout`.
- **Adaptive planning speed (V18)**:
  - Thinking toggle now means adaptive effort: ON = `off` for simple commands /
    `medium` for complex ones (auto one-shot `medium` retry if an `off` turn fails);
    OFF = always `off`.
  - Faster settle (`app_response_timeout_s` 0.6 s default), capped UIA prompt
    size, extra local instant commands, auto app hotwords, duplicate/short-noise
    filters, and a same-click-no-screen-change guard.
- **Voiceprint lock / speaker verification (optional, local & non-blocking)**:
  - `scripts/speaker_lock.py` runs CAM++ (`campplus_zh_cn.onnx`, 192-d embeddings)
    locally on CPU via `sherpa-onnx`. Audio never leaves the machine and raw audio
    is never saved (only embedding vectors in `~/.freefall/speaker_profile.json`).
  - Settings panel adds page 5 「声纹锁」: toggle, 3 sensitivity presets
    (loose 0.32 / standard 0.38 / strict 0.46), and a 15-second enrollment button.
  - **Fail-open & never-hang**: HUD never switches to a "verifying voice" state;
    checks run on isolated threads with a hard **0.85 s timeout** — timeout or any
    error passes the command through as the owner.
  - While enabled, strangers' speech does not interrupt a running task (speech is
    pre-checked before pausing the task), and unverified early-scroll/clause
    shortcuts are disabled. Physical Ctrl taps always work.
  - Voiceprint files and model binaries are git-ignored; missing model weights
    auto-download on first use.
- **Cursor visibility, trajectories & fine mouse nudges**:
  - Planner screenshots get a cyan crosshair ring drawn at the live cursor
    position (`brain/loop.py::_frame_with_cursor_badge`, copy only), plus prompt
    guidance to compute offsets from the crosshair.
  - Mouse moves glide smoothly (`act/windows.py` interpolation) and left/right
    clicks show a brief expanding ring overlay excluded from capture
    (`SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`).
  - Local zero-model mouse nudges: 「往右移一点 / 往左移80 / 往上一点」
    (`parse_mouse_nudge`, 10–800 px) and 「点一下 / 点击这里」 execute immediately
    (~0.1 s) without waiting on the planner or voiceprint, yielding any running
    task. Pure filler sounds (「嗯嗯嗯 / 啊 / 哦」) are ignored.
- **Single-gesture open / `double #N` & 「退下吧」 dismissal**:
  - New `double #N` element double-click (live centre lookup, 80 ms click gap) and
    prompt rules forbidding single-click-then-click-again when opening folders,
    drives or apps.
  - Saying 「退下吧 / 你退下吧 / 你可以退下了 / 退出语音助手」 locally cancels the
    active task and closes the voice capsule immediately (does not close other
    windows or misfire on 「退出全屏」).
- **Stability root-cause fixes**:
  - `release_inputs()` no longer sends unconditional `MOUSEEVENTF_RIGHTUP` on task
    stop (which caused Windows to pop a context menu under the cursor after every
    stop/voice-interrupt); it now releases only keys/buttons that are actually down.
  - The daemon `worker` loop is wrapped in a per-iteration exception guard with
    traceback logging so a malformed event can never kill the thread that handles
    Ctrl taps and Cancel clicks.
  - Close latch suppresses late stream/UI callbacks from resurrecting the capsule
    after cancel; Ctrl double-tap overrides an open settings panel; selftest updated.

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

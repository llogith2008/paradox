# Multi-Task Execution, Cross-Platform OS Controls & Telegram TinyASR Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Enable PARADOX to decompose and sequentially execute multi-task prompts with per-task verification, add comprehensive native Windows 11 & Linux system controls (brightness, theme, Wi-Fi/BT, lock, window snap, virtual desktops, battery/net diagnostics, screenshots, notifications, settings URIs), and replace cloud-API voice STT with Telegram's open-source on-device **TinyASR** (plus native OS zero-API TTS).

**Architecture:** Three focused modules inside `desktop-rust/crates/paradox-node/src/agent/` keep `Cargo.toml` and `Cargo.lock` 100% unchanged:
1. `sys_control.rs` — cross-platform native OS command adapter (Windows Win32/PowerShell/WinRT/SendInput + Linux `wpctl`/`pactl`/`brightnessctl`/`nmcli`/`bluetoothctl`/`gsettings`/`wmctrl`/`notify-send`/`powerprofilesctl`).
2. `task_planner.rs` — deterministic multi-task splitter (+ optional LLM fallback for complex prose) driving a sequential verified subtask queue inside `LocalAgent`, with cancel checks, `NeedsCommandApproval` pause/resume, and receipt summaries.
3. `tinyasr.rs` + updated `voice.rs` — on-device **Telegram TinyASR** (`github.com/dkaraush/tinyasr`, `TelegramMessenger/TinyASR` Apache 2.0 INT4 `.tzf.gz` packs: `en-ru-uk.tzf.gz` ~33.4 MB, `ta-te-kn-ml.tzf.gz` ~38.7 MB) with one-click installer/downloader, automatic Windows `System.Speech.Recognition` offline fallback, and native zero-API OS TTS (`System.Speech.Synthesis` on Windows, `spd-say`/`espeak-ng`/`espeak` on Linux).

**Tech Stack:** Rust 2021 (`rust-version = "1.78"`), existing workspace dependencies only (`paradox-platform`, `paradox-node`, `paradox-ui`, `tokio`, `reqwest`, `serde_json`, `chrono`, `uuid`, `egui`). **Zero `Cargo.toml` / `Cargo.lock` changes.**

**Spec:** User request (2027-01-01):
1. Multi-task prompts in one message must work reliably across all requested tasks.
2. Research, analyze, and implement comprehensive Windows & Linux native system controls, features, and commands.
3. Remove separate cloud voice API dependency and integrate Telegram's latest open-source tiny voice model (**TinyASR**) natively for STT alongside zero-API local TTS.

## Research Summary

### 1. Telegram TinyASR (`tinyue` → `TinyASR`)
- **Official name:** **TinyASR** (Apache 2.0) — Rust inference library (`github.com/dkaraush/tinyasr`, C API / WASM / PyPI wrapper `tinyasr`) with weights on Hugging Face (`TelegramMessenger/TinyASR`).
- **Model footprint:** ~33–39 MB INT4 quantized Zipformer/Zapformer transducer per language pack, ~100–120 MB RAM, **60–150× real-time on CPU**, zero GPU and zero API keys.
- **Relevant packs for Logith:**
  - `models/en-ru-uk.tzf.gz` (~33.4 MB) — English (default `en`).
  - `models/ta-te-kn-ml.tzf.gz` (~38.7 MB) — Tamil, Telugu, Kannada, Malayalam (`ta`).
  - Utility models: `models/tinylid.bin.gz` (~4 MB), `models/silero_vad.onnx.gz` (~1.94 MB), `models/tinypar.tpar.gz` (~700 KB).
- **TTS note:** TinyASR is STT-only (speech recognition). Native OS TTS (`System.Speech.Synthesis.SpeechSynthesizer` on Windows, `spd-say`/`espeak-ng` on Linux) remains 0 MB, 0 API key, and instant.
- **Why CLI/Python runtime + direct HF cache:** `dkaraush/tinyasr` publishes library source (no standalone release exe) and CI runs `cargo test --workspace --locked` with no local `cargo`. Using the `tinyasr` PyPI binary wheel (`uv tool install --python 3.12 --no-build tinyasr` or `pip install --only-binary=:all: tinyasr`) plus direct `reqwest` pack download gives full native on-device TinyASR execution with **zero `Cargo.lock` drift**.

### 2. Windows 11 vs Linux Native System Control Matrix

| Control | Windows 11 | Linux | Risk Tier |
|---|---|---|---|
| Volume (`max`/`mute`/`unmute`/`up`/`down`/`%`) | `VK_VOLUME_*` (`SendInput`) | `wpctl` → `pactl` → `XF86Audio*` | Safe Auto |
| Media (`play/pause`, `next`, `prev`, `stop`) | `VK_MEDIA_*` (`SendInput`) | `playerctl` → `XF86Audio*` | Safe Auto |
| Brightness (`up`/`down`/`N%`) | WMI `WmiMonitorBrightnessMethods` | `brightnessctl set` | Safe Auto |
| Dark / Light Mode | Registry `Personalize\AppsUseLightTheme` + `SystemUsesLightTheme` | `gsettings` `color-scheme` | Safe Auto |
| Wi-Fi / Bluetooth Toggle | WinRT `Windows.Devices.Radios` (+ `ms-settings:` fallback) | `nmcli radio wifi` / `bluetoothctl power` | Safe Auto |
| Power Profile | `powercfg` query / scheme | `powerprofilesctl set` | Safe Auto |
| Lock Screen | `rundll32.exe user32.dll,LockWorkStation` | `loginctl lock-session` | Safe Auto |
| Sleep / Suspend | `rundll32.exe powrprof.dll,SetSuspendState 0,1,0` | `systemctl suspend` | **Confirm** |
| Window Snap (Left/Right/Max/Min/Restore) | `Win+Left/Right/Up/Down` | `wmctrl` / `xdotool` (`Super+Left/Right/Up/Down`) | Safe Auto |
| Show Desktop / Task View / Close Window | `Win+D`, `Win+Tab`, `Alt+F4` | `Super+D`, `Super+Tab`, `Alt+F4` | Safe Auto (Alt+F4 safe) |
| Virtual Desktops (New / Next / Prev) | `Win+Ctrl+D` / `Right` / `Left` | `Ctrl+Alt+Right` / `Left` | Safe Auto |
| Diagnostics (Battery, IP, Disk, Top Procs) | `Win32_Battery`, `ipconfig`, `Get-Volume`, `Get-Process` | `upower`/`/sys/class/power_supply`, `ip -brief addr`, `df -h`, `ps` | Safe Auto |
| Screenshot to File | `platform.capture_screen()` → `Pictures/PARADOX/` PNG | `platform.capture_screen()` → `~/Pictures/PARADOX/` PNG | Safe Auto |
| Desktop Notification | PowerShell WinRT Toast / Balloon | `notify-send` | Safe Auto |
| Settings URIs | `ms-settings:sound/display/network-wifi/bluetooth/batterysaver/colors/windowsupdate/privacy/appsfeatures/taskbar/storage` | `gnome-control-center` / `xdg-open` | Safe Auto |
| Empty Recycle Bin / Trash | `Clear-RecycleBin -Force` | `trash-empty` | **Confirm** |

### 3. Multi-Task Prompt Decomposition
- Monolithic prompts cause context mixing, skipped subtasks, and wasted VLM steps.
- Deterministic clause splitting handles `;`, newlines, `" then "`, `" after that "`, `" and then "`, `" also "`, `" next "`, and verb-gated `" and "` **without** breaking single-app compound goals like `"open ms paint and draw a smiley emoji"`.
- Optional cheap `VisionTier::Fast` LLM planner runs only when `looks_multi_task()` detects multiple clauses that rules couldn't split (capped at 6 subtasks).
- Sequential execution runs each subtask strictly in order with cancel checks, `TraceLogger` receipts, and a unified status summary (`[1/3] ✓ ...`, `[2/3] ✓ ...`, `[3/3] ...`).

## Global Constraints
- Zero modifications to `Cargo.toml` or `Cargo.lock`.
- Zero cloud voice API key required for STT/TTS.
- Destructive/disruptive system controls (`Sleep`, `EmptyRecycleBin`) require explicit confirmation in `AutonomousSafe` / `ConfirmMutating`.
- Secret redaction in `TraceLogger` stays enforced.
- All code verified on both `windows-latest` and `ubuntu-latest` via GitHub Actions `build-desktop-rust.yml`.

## Review Focus
- **Compound single-app prompt NOT falsely split:** `"open ms paint and draw a smiley emoji"` must stay 1 subtask (`GuiCursor`) so pre-launch works, whereas `"open ms paint and draw a smiley emoji, then set volume to 80% and turn on dark mode"` splits cleanly into 3 subtasks.
- **No cloud voice API prompt:** `voice.rs` must NEVER call Gemini or OpenAI APIs for STT — if `TinyASR` is missing, return a clear local setup message instructing/triggering one-click offline install.
- **Subtask failure / cancel isolation:** Pressing `Stop` or `Esc×2` during subtask 1 of 3 must stop subtasks 2 and 3 from running.
- **Dangerous system action gating:** `"sleep the laptop"` and `"empty recycle bin"` must return `NeedsCommandApproval` instead of running silently in `AutonomousSafe`.
- **Injection-safe PowerShell / shell execution:** Notification titles/bodies, screenshot paths, and brightness values must be strictly sanitized/validated or passed via stdin/numeric clamps.

---

## File Structure
- **Create:** `desktop-rust/crates/paradox-node/src/agent/sys_control.rs` — unified `SystemCommand` enum + Windows/Linux native executors + unit tests.
- **Create:** `desktop-rust/crates/paradox-node/src/agent/task_planner.rs` — `decompose_prompt`, `looks_multi_task`, `SubTask`, `SubTaskResult` + unit tests.
- **Create:** `desktop-rust/crates/paradox-node/src/agent/tinyasr.rs` — `TinyAsrPack`, `TinyAsrStatus`, `TinyAsrManager` (detect CLI/Python, one-click install via `uv`/`pip`, direct HF `.tzf.gz` pack download, local WAV transcription, zero-API Windows fallback) + unit tests.
- **Modify:** `desktop-rust/crates/paradox-node/src/agent/voice.rs` — remove Gemini/OpenAI cloud STT API code completely; route STT strictly through `TinyAsrManager` (+ Windows offline `System.Speech.Recognition` fallback) while keeping native OS `LocalTts`.
- **Modify:** `desktop-rust/crates/paradox-node/src/agent/host_router.rs` — add `HostAction::SystemControl(SystemCommand)` and expanded Windows/Linux URI & command routes.
- **Modify:** `desktop-rust/crates/paradox-node/src/agent/mod.rs` — export new modules, add sequential verified multi-task execution in `LocalAgent::handle_chat_with_hooks`, and wire `SystemControl` confirmation gates.
- **Modify:** `desktop-rust/crates/paradox-ui/src/worker.rs` — switch local voice path to `TinyAsrManager` (works even without cloud LLM keys!), add `CheckTinyAsr`, `InstallTinyAsr { pack }`, `SetTinyAsrPack(TinyAsrPack)`.
- **Modify:** `desktop-rust/crates/paradox-ui/src/app.rs` — add **Offline Voice (Telegram TinyASR)** card inside `Models` tab (zero API key required, status pill, `English`/`Tamil` pack selector, one-click Install button) and allow local voice UI when TinyASR is ready.

---

### Task 1: Cross-Platform Native System Controls (`sys_control.rs`)
- [ ] Write `SystemCommand` enum (`BrightnessUp/Down/Set`, `ThemeDark/Light`, `Wifi(bool)`, `Bluetooth(bool)`, `PowerProfile(String)`, `LockScreen`, `Sleep`, `WindowSnap(SnapDir)`, `ShowDesktop`, `TaskView`, `CloseWindow`, `VirtualDesktop(VDeskAction)`, `BatteryStatus`, `NetworkInfo`, `DiskInfo`, `TopProcesses`, `TakeScreenshot`, `Notify { title, body }`, `EmptyRecycleBin`).
- [ ] Implement safe Windows & Linux native execution (sanitized args, numeric clamps, zero shell injection, `requires_confirmation()` returning `true` for `Sleep` and `EmptyRecycleBin`).
- [ ] Add unit tests covering safety classification, clamping, and MockPlatform window-snap/key actions.

### Task 2: Multi-Task Prompt Decomposer & Verified Queue (`task_planner.rs`)
- [ ] Implement `decompose_prompt`, `looks_multi_task`, `SubTaskResult`, and `format_multitask_summary`.
- [ ] Add unit tests verifying `"open ms paint and draw a smiley emoji"` stays 1 task while `"open chrome and set volume to 80%, then turn on dark mode and check battery"` splits into 4 exact subtasks, and `"open paint and draw a smiley, then play a song"` splits into 2 exact subtasks.

### Task 3: Native Telegram TinyASR Manager & Cloud-API Removal (`tinyasr.rs`, `voice.rs`)
- [ ] Implement `TinyAsrPack` (`En`, `Ta`, `Auto`), `TinyAsrStatus`, `detect_tinyasr()`, `download_pack()`, `install_tinyasr()`, and `transcribe_wav_local()` (plus Windows `System.Speech.Recognition` zero-API fallback).
- [ ] Remove `transcribe_gemini`, `transcribe_openai_whisper`, `build_openai_audio_multipart`, and `transcribe_wav_from_vault` from `voice.rs`.
- [ ] Add unit tests for pack metadata, HF URLs, CLI JSON parsing, temp-file cleanup, and stop phrases.

### Task 4: Wire Multi-Task Queue & System Controls into `host_router.rs` and `agent/mod.rs`
- [ ] Add `HostAction::SystemControl(SystemCommand)` and expanded `ms-settings:` URI aliases (`batterysaver`, `colors`, `windowsupdate`, `privacy`, `appsfeatures`, `taskbar`, `storage`).
- [ ] Execute `decompose_prompt` (+ optional LLM planner fallback when `looks_multi_task`) sequentially inside `LocalAgent::handle_chat_with_hooks`, honoring `cancel_flag`, logging each subtask to `TraceLogger`, and pausing cleanly on `NeedsCommandApproval`.
- [ ] Add unit tests verifying multi-task execution order, cancel isolation, and confirmation gating for `Sleep` / `EmptyRecycleBin`.

### Task 5: Wire Zero-API TinyASR Voice into `paradox-ui` (`worker.rs`, `app.rs`)
- [ ] Replace cloud STT call in `worker.rs` with `TinyAsrManager` (works offline even without unlocking cloud LLM keys!).
- [ ] Add `CheckTinyAsr`, `InstallTinyAsr`, `SetTinyAsrPack` commands and `TinyAsrStatusChanged` / `TinyAsrInstallStatus` events.
- [ ] Add **Offline Voice (Telegram TinyASR)** card to `DeckTab::Models` in `app.rs` and update local voice status labels.

### Task 6: Push, Verify Windows & Linux CI & Update Walkthrough
- [ ] Commit all changes (excluding `intabox.txt`, `.env`, `.env2`), push to `origin/main`.
- [ ] Watch GitHub Actions `build-desktop-rust.yml` until BOTH `windows-latest` and `ubuntu-latest` pass `cargo test --workspace --locked`, release builds, and artifact uploads.
- [ ] Update `walkthrough.md` with final commit SHA, green CI run ID, artifact IDs, OS control matrix, and TinyASR setup note.

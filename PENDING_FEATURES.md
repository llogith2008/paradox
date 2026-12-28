# Pending / Optional Features — PARADOX for Linux

This file tracks optional system setups that require host hardware or packages outside the core container, plus what is already built and verified.

## Ready in v2 (Software-Complete)
- **System Readiness Checker** (`GET /api/system/readiness` and *Tools, readiness & evals* modal): live detection of `adb`, `blender`, `tesseract`, `ffmpeg`, `git`, `calendar.ics`, and `~/.paradox/.env`.
- **Android ADB Bridge** (`PHONE_LIST`, `PHONE_SCREENSHOT`, `PHONE_OPEN_APP`, `PHONE_TAP`, `PHONE_TYPE`, `PHONE_SWIPE`, `PHONE_KEY`, `PHONE_CALL`, `PHONE_NOTIFICATIONS`): code complete; requires host `adb` binary + USB/Wireless debugging.
- **Zero-Dependency Chart Rendering** (`render_data_chart` in `paradox/research/visual_gen.py`): pure-Pillow high-DPI bar/line fallback active when `matplotlib` is absent.
- **Skydive-Inspired Frame-Delta Stream** (`FrameDeltaStream`, `POST /api/vision/frame-delta`, `GET /api/vision/stream-stats`): perceptual hashing, ROI bounding-box delta detection, and live bandwidth/skip telemetry.
- **Multi-Agent DAG Orchestrator v2** (`paradox/orchestrator/engine.py`, `/api/orchestrator/*`): Kahn topological wave execution, context isolation, shared blackboard, `forward_message`, mid-run steering & cancellation, stall guard, budget enforcement, git worktree patch capture, and optional adversarial verifier.
- **Automated Evaluation Suite** (`python -m evals.run_evals`, `/api/evals/latest`, `/api/evals/run`): 52 stratified cases + efficiency & security gates.

## Optional Host-Only Activations
1. **Android ADB**
   ```bash
   sudo apt update && sudo apt install -y android-tools-adb
   adb devices -l
   ```
2. **Blender Live 3D Bridge Add-on**: `BLENDER_CREATE` works whenever `blender` is installed. To live-edit in an open Blender window (`BLENDER_LIVE`), run `BLENDER_INSTALL_ADDON` and enable **PARADOX Live 3D Bridge** in Blender Preferences → Add-ons.
3. **Google Calendar ICS Feed**: `CALENDAR_LIST` / `CALENDAR_ADD` use `~/.paradox/calendar.ics`. Add `CALENDAR_ICS_URL` in `~/.paradox/.env` for read sync with Google Calendar.
4. **PipeWire Echo Filter & Global Shortcut**: Run `AUDIO_ECHO_FILTER` (`enable`) or `HOTKEY_SETUP` (`<Super>j`) on a Linux desktop session.

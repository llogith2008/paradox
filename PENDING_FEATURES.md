# Pending / Optional Features — PARADOX for Linux

This file tracks optional system setups deferred for later (excluded: heavy local Ollama CPU brain and personal saved-file indexing).

## 1. Optional Android ADB Bridge (System Setup Pending)
- **Status**: Tool code implemented (`PHONE_LIST`, `PHONE_SCREENSHOT`, `PHONE_OPEN_APP` in `paradox/tools/phone_tools.py`), system `adb` binary not yet installed.
- **Capabilities once enabled**:
  - List connected Android devices and battery levels (`PHONE_LIST`)
  - Capture phone screen images into `~/.paradox/artifacts/phone/` (`PHONE_SCREENSHOT`)
  - Launch supported apps or URLs on connected Android devices (`PHONE_OPEN_APP`)
- **Setup steps when ready**:
  1. Install ADB on Ubuntu:
     ```bash
     sudo apt update && sudo apt install -y android-tools-adb
     ```
  2. Enable **Developer options → USB debugging** (or **Wireless debugging**) on your Android phone.
  3. Connect the phone over USB (or `adb pair` / `adb connect`) and approve **Allow USB debugging** on the phone screen.
  4. Verify from terminal:
     ```bash
     adb devices -l
     ```

---

## 2. Optional Add-On Activation (Already Built, Activate Anytime)
- **Blender Live 3D Bridge Add-on**: `BLENDER_CREATE` works immediately with Blender 5.3.1 (`/snap/bin/blender`). To also live-edit inside an open Blender window (`BLENDER_LIVE`), ask PARADOX to run `BLENDER_INSTALL_ADDON` and enable **PARADOX Live 3D Bridge** in Blender Preferences → Add-ons.
- **Google Calendar Feed Sync**: `CALENDAR_LIST` / `CALENDAR_ADD` work immediately with `~/.paradox/calendar.ics`. Optionally add `CALENDAR_ICS_URL` in `~/.paradox/.env` to also read a Google Calendar ICS feed.
- **PipeWire Echo Filter & Global Shortcut**: Ask PARADOX to run `AUDIO_ECHO_FILTER` (`enable`) or `HOTKEY_SETUP` (`<Super>j`) whenever desired.

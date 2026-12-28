# Real-Time Desktop Loop (Skydive / FlashCUA)

Use this skill for low-latency closed-loop desktop control.

## Rules
1. **Prefer PARADOX-RIL for single-step GUI reflexes** (`«click x,y»`, `«type! "…"»`, `«key ctrl+l»`, `«open app»`, `«wait 250»`) over verbose JSON blocks when latency matters.
2. **Respect Δt and OS settle timing**: never spam duplicate clicks while a window animation or page load is still running. Use `WAIT_SETTLE` or `FrameDeltaStream.wait_for_change()` to verify the screen actually changed and settled.
3. **Never confuse headless mode with missing apps**: when telemetry shows `Mode: Headless (no GUI desktop)`, use file/web/code tools instead of GUI launchers.
4. **Always yield to barge-in**: when the user interrupts via voice, Stop, or `POST /api/duplex/barge-in`, immediately abort queued reflex actions.

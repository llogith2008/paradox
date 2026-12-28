# GUI Grounding Pro (Agent S2 + ScreenSpot-Pro)

Use this skill when locating buttons, inputs, menus, or icons on Linux desktop screens.

## Escalation Ladder (`HybridGrounder`)
1. **Tier 0 — AT-SPI2 Accessibility Tree**: Fast, exact, zero LLM tokens. Always try first for native GTK/Qt/Electron apps.
2. **Tier 1 — Local Tesseract OCR Bounding Box**: Fast local word/phrase match, zero LLM tokens. Use when AT-SPI2 tree is empty or stale.
3. **Tier 2 — System-2 VLM Grounding**: High-resolution ROI crop + VLM fallback for unlabeled icons, canvas apps, CAD, or dense tables.

## Verification
- Confirm element center lies inside visible bounds before clicking.
- After clicking/typing, verify visual change via `FrameDeltaStream` rather than assuming success.

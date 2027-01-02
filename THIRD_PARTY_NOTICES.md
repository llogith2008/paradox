# Third-Party Notices — PARADOX Desktop Bundle

## 1. PARADOX Desktop (`paradox-ui`, `paradox-node`)
- License: **MIT**
- Copyright (c) PARADOX contributors.

## 2. Telegram TinyASR (`paradox-tinyasr` + `models/tinyasr/*`)
- Source: https://github.com/dkaraush/tinyasr / https://huggingface.co/TelegramMessenger/TinyASR
- License: **Apache-2.0**
- Role: Offline speech-to-text (English + Tamil, Silero VAD).

## 3. Legacy Piper English TTS (`piper/` + `models/tts/en_US-lessac-medium.onnx`)
- Source: https://github.com/rhasspy/piper (`2023.11.14-2`)
- License: **MIT**
- Role: Standalone offline English neural TTS executable.

## 4. Piper1-GPL Tamil TTS Sidecar (`piper-ta/` + `models/tts/ta_IN-rasa_female-medium.onnx`)
- Sidecar Source: https://github.com/OHF-Voice/piper1-gpl (PyPI `piper-tts`) & `espeak-ng` (**GPL-3.0-or-later**)
- Voice Model: `tinisoft/piper-ta_IN-rasa_female-medium` (trained on AI4Bharat Rasa Tamil dataset, **CC-BY-4.0**)
- License: Sidecar is **GNU General Public License v3.0 or later (GPL-3.0-or-later)**; voice weights are **CC-BY-4.0**.
- Boundary: `piper-ta` is packaged and invoked strictly as an **isolated OS subprocess** communicating over UTF-8 stdin and temporary WAV files — it is **not** linked into `paradox-ui` or `paradox-node`.
- Corresponding source for `piper-tts`, `espeak-ng`, and the wrapper script (`scripts/build_piper_ta.py`) is available from the official upstream repositories above and this repository.
- Full GPL-3.0 text is distributed alongside the sidecar at `piper-ta/LICENSE-GPL-3.0.txt` (fetched from `https://www.gnu.org/licenses/gpl-3.0.txt` during release bundling).

# J.A.R.V.I.S — Linux Personal AI Assistant (Phase 1 Core)

Modular, voice-enabled AI assistant built natively for Linux with a sci-fi holographic HUD desktop UI.

## Phase 1 Capabilities
- **Dual-Provider AI Brain (`jarvis/ai/`)**:
  - **Primary**: Google Gemini (`gemini-3.1-flash-lite`, `gemini-3-flash-preview`, `gemini-3.1-pro-preview`) — strong English, Tamil, and Tanglish reasoning & adaptive conversation.
  - **Fallback / Ultra-Fast**: NVIDIA NIM (`nvidia/nemotron-3.5-bolt-e4b` sub-second responses, `nvidia/nemotron-3.5-lightning-30b-a3b`, `mistralai/mistral-large-4-1t-a52b`, `moonshotai/kimi-k3.1-pro`).
  - Live provider health checks, hot-swapping without restarts, and automatic failover.
- **Adaptive Identity & Multilingual Support (`jarvis/ai/personality.py`)**:
  - Automatically detects **English**, **Tamil (`தமிழ்`)**, and **Tanglish**, plus user stress/frustration cues.
  - Short replies for simple queries, deeper structured explanations when requested.
- **Voice System (`jarvis/voice/`)**:
  - Browser Web Speech recognition (`en-IN`, `en-US`, `ta-IN`) with continuous listening, `"Hey Jarvis"` wake-word gating, barge-in interruption, and immediate stop.
  - Neural TTS (`edge-tts`) with English, Tanglish, and Tamil voices, adjustable speed (`0.75x–1.50x`), and offline Linux fallback (`spd-say` / `espeak-ng`).
- **Memory & Conversation Store (`jarvis/memory/`)**:
  - SQLite persistence in `~/.jarvis/memory.db` for conversation history and long-term memories.
  - Built-in credential/secret filter blocking passwords, API keys, and OTPs.
- **Holographic HUD Desktop UI (`jarvis/server/static/`)**:
  - Canvas reactor core transitioning between Electric Cyan (`Standby` / `Listening`) and Stark Gold-Orange (`Thinking` / `Speaking`) with live WebAudio frequency bars, Linux telemetry, and interactive Model/Voice/Memory drawers.

## Quick Setup (Portable)

```bash
git clone <your-repo-url> jarvis-hackathon
cd jarvis-hackathon
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # add your own API keys
```

## Run JARVIS

```bash
./launch_jarvis.sh
```

Or run the server directly and open `http://127.0.0.1:8765` in Google Chrome:

```bash
.venv/bin/uvicorn jarvis.server.app:app --host 127.0.0.1 --port 8765
```

## Run Tests

```bash
.venv/bin/pytest -v
```

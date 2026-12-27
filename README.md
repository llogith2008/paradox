# J.A.R.V.I.S // Linux Neural Command Center

A local-first, multimodal **Personal AI Operating System for Linux** featuring a holographic web HUD, real-time voice (STT/TTS + PipeWire AEC), dual-brain LLM routing, native Linux desktop automation (`AT-SPI2` + Wayland/X11 input), persistent WhatsApp Web integration, Blender 3D studio & AI 3D asset generation, and a 167-tool execution engine.

---

## Key Capabilities

- **Multi-Provider AI Brain (`jarvis/ai/`)**: Unified `ModelRouter` with automatic fallback across **Gemini**, **NVIDIA NIM**, **Groq**, and custom OpenAI-compatible endpoints (`APEX_MIND_*`).
- **167-Tool Modular Ecosystem (`jarvis/tools/`)**:
  - **Linux Desktop Deep Access (`AT-SPI2`)**: Inspect open windows, read UI trees, click buttons, type text, and control media (`MPRIS`).
  - **WhatsApp Web Bridge (`jarvis/whatsapp/`)**: Persistent Playwright session for `WHATSAPP_STATUS`, `WHATSAPP_FIND`, `WHATSAPP_READ`, `WHATSAPP_DIGEST`, confirmation-gated `WHATSAPP_SEND`, and 5-minute background monitoring (`WHATSAPP_MONITOR_START` / `STOP`).
  - **Blender 3D Studio (`jarvis/blender/`)**:
    - `BLENDER_SEARCH_ASSET` + `BLENDER_IMPORT_ASSET`: Search and import 522+ free CC0 photorealistic 3D models from PolyHaven into a Cycles studio scene.
    - `BLENDER_GENERATE_3D`: Text-to-3D `.glb` pipeline supporting **Tripo3D API**, **Meshy v2 API**, and free fallback (`FLUX.1-schnell` / `Z-Image-Turbo` -> `Hunyuan3D-2` / `TripoSG`).
    - `BLENDER_CREATE` & `BLENDER_LIVE`: AST-validated `bpy` modeling and live TCP bridge add-on.
  - **Web, Research & Builders (`jarvis/research/`)**: Multi-page web builder, Playwright browser automation, YouTube-to-PDF, styled PDF/PPTX generators, and visual QA auditing.
  - **Voice & Vision (`jarvis/voice/`, `jarvis/vision/`)**: Whisper STT, Edge/Piper/Cartesia TTS, PipeWire hardware echo cancellation (`aec.py`), camera capture, screen capture, and Circle-to-Search overlay.
  - **Autonomous Planner & Routines (`jarvis/planner/`, `jarvis/system/`)**: DAG-based step execution, SQLite long-term memory, reminders, scheduled daily routines, and background alerts.

---

## System Architecture

```mermaid
flowchart TD
    UI["Holographic Web HUD + Tray / Floating Orb"] --> Server["FastAPI + WebSocket Server (jarvis/server/app.py)"]
    Server --> Context["Conversation & Memory Engine (jarvis/memory/)"]
    Context --> Router["ModelRouter: Gemini / NVIDIA / Groq / Custom (jarvis/ai/)"]
    Router --> Planner["DAG Planner & Replan Engine (jarvis/planner/)"]
    Planner --> Tools["167-Tool Registry (jarvis/tools/)"]
    Tools --> Desktop["Linux AT-SPI2 + Screen/Input + Tray (jarvis/apps/, jarvis/vision/)"]
    Tools --> Comms["WhatsApp Web Bridge + IMAP/SMTP + ADB (jarvis/whatsapp/)"]
    Tools --> Studio["Blender Cycles + PolyHaven + AI 3D (jarvis/blender/)"]
    Tools --> Web["Playwright Browser + Web/PDF/PPTX Builders (jarvis/research/)"]
    Server --> Ticker["Background Ticker: Reminders, Routines, WhatsApp Monitor"]
```

### Package Map

| Package | Responsibility |
| :--- | :--- |
| `jarvis/config.py` | OS-local `.env` loader (`~/.jarvis/.env`), `DATA_DIR`, `Settings`, provider key resolution |
| `jarvis/ai/` | `ModelRouter`, Gemini/NVIDIA/Groq/Custom providers, `personality.py` prompt builder |
| `jarvis/server/` | FastAPI HTTP + WebSocket server, static holographic HUD, background tickers |
| `jarvis/memory/` | SQLite `memory.db` (conversations, long-term memories, reminders, routines, macros, audit log) |
| `jarvis/planner/` | Multi-step task planner, parallel DAG execution, failure replanning |
| `jarvis/tools/` | 23 tool modules registering 167 tools across system, files, web, comms, Blender, dev, vision |
| `jarvis/apps/` | `AT-SPI2` UI inspection/control, `MPRIS` media control, `CLI-Anything` bridge |
| `jarvis/blender/` | Validated `bpy` studio wrapper, live Blender add-on, PolyHaven CC0 & AI 3D `.glb` pipeline |
| `jarvis/whatsapp/` | Persistent Playwright WhatsApp Web bridge |
| `jarvis/research/` | Headless/interactive browser, web/PDF/PPTX/chart/image builders, YouTube & visual QA |
| `jarvis/voice/` | Whisper STT, Edge/Cartesia/Piper TTS, wake word, PipeWire AEC |
| `jarvis/vision/` | Screen/camera capture, Circle-to-Search, Wayland/X11 input control |
| `jarvis/desktop/` | Floating orb (QML/Qt), system tray applet, Circle-to-Search overlay |
| `jarvis/mcp/` | Model Context Protocol (MCP) client bridge |
| `jarvis/skills/` | 12 built-in Markdown engineering/workflow skills |

---

## Security & Secret Isolation

1. **OS-Local Secrets Only**: All API keys and personal credentials are stored in `~/.jarvis/.env` with `chmod 600` (`-rw-------`). The `.env` file is strictly gitignored and never included in the repository.
2. **Sensitive-Data Filtering**: `MemoryStore` (`jarvis/memory/store.py`) and tool output redactors block/redact API key patterns (`AIza...`, `nvapi-...`, `hf_...`, `gsk_...`, `sk-...`, `ghp_...`) from long-term memory and logs.
3. **Filesystem & Code Sandboxes**:
   - File tools (`jarvis/tools/file_tools.py`) restrict access to the user's home directory and block `.ssh`, `.gnupg`, `.pki`, `.aws`, `.env`, `shadow`, `passwd`.
   - Blender `bpy` scripts pass AST validation (`validate_blender_script`) blocking `os`, `subprocess`, `shutil`, `sys`, `eval`, `exec`, `open`.
4. **Confirmation Gates**: Sensitive actions (`WHATSAPP_SEND`, `EMAIL_SEND`, `ROUTINE_DELETE`, `BLENDER_INSTALL_ADDON`, power/system actions) require explicit user confirmation.

---

## Portable Setup & Run

```bash
git clone <your-repo-url> jarvis-hackathon
cd jarvis-hackathon
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Keep secrets ONLY on your OS (never commit .env):
mkdir -p ~/.jarvis
cp .env.example ~/.jarvis/.env
chmod 600 ~/.jarvis/.env
# Edit ~/.jarvis/.env and add your GEMINI_API_KEY (and optional keys)
```

Launch JARVIS:
```bash
./launch_jarvis.sh
```
Or run the server directly and open `http://127.0.0.1:8765`:
```bash
.venv/bin/uvicorn jarvis.server.app:app --host 127.0.0.1 --port 8765
```

### Run Tests
```bash
.venv/bin/pytest -v
```
All **115 unit tests** pass across config, memory, routing, tools, planner, WhatsApp bridge, Blender, voice, vision, and server APIs.

---

## Detailed Engineering Documentation

- [API Integration, Personal Data & OS Security Guide](docs/API_AND_SECURITY.md)
- [Development Evolution, Architecture Decisions & Evaluation Report](docs/DEVELOPMENT_EVOLUTION.md)
- [Cloud / Docker Deployment Guide](CLOUD_DEPLOY.md)

# P.A.R.A.D.O.X — Linux Neural Command Center

A local-first, modular-monolith **Personal AI Operating System for Linux** built with FastAPI, WebSockets, SQLite (`FTS5`), Playwright, Linux `AT-SPI2`, Whisper/Edge-TTS, and Blender 3D integration.

---

## Table of Contents

- [Project Overview](#project-overview)
- [Problem Statement & Solution](#problem-statement--solution)
- [Key Features & Implementation Status](#key-features--implementation-status)
- [System Architecture](#system-architecture)
  - [Overall System Architecture](#overall-system-architecture)
  - [AI Routing & Tool Execution Architecture](#ai-routing--tool-execution-architecture)
  - [Data Flow & Sequence Diagrams](#data-flow--sequence-diagrams)
- [Technology Stack](#technology-stack)
- [Project Directory Structure](#project-directory-structure)
- [Core Modules](#core-modules)
- [Database Architecture](#database-architecture)
- [API Documentation](#api-documentation)
- [Installation and Setup](#installation-and-setup)
- [Environment Variables](#environment-variables)
- [Running the Application](#running-the-application)
- [Docker & Deployment](#docker--deployment)
- [Security and Reliability](#security-and-reliability)
- [Testing](#testing)
- [Known Limitations & Future Enhancements](#known-limitations--future-enhancements)
- [Contribution Guidelines](#contribution-guidelines)
- [License](#license)

---

## Project Overview

`paradox-linux` (`pyproject.toml`, v`0.1.0`) is a Python 3.11+ desktop assistant server and holographic browser HUD (`http://127.0.0.1:8765`) designed specifically for Linux desktops (Ubuntu/GNOME, X11/Wayland). It combines multi-provider LLM routing, a 167-tool execution registry, persistent SQLite memory with `FTS5` search, voice I/O, desktop UI automation, WhatsApp Web messaging/monitoring, and Blender 3D asset & Cycles rendering pipelines.

---

## Problem Statement & Solution

**Problem:** Most open-source AI assistants are either chat-only wrappers or Windows-specific (`UIA COM`), lack persistent local memory, cannot inspect/control Linux desktop windows safely, and fail when asked to create complex 3D assets from raw code.

**Solution:** PARADOX implements a unified **Modular Monolith + Client-Server + Multi-Provider Agent** architecture on Linux:
- **Multi-provider LLM routing** (`Gemini`, `NVIDIA NIM`, `Groq`, custom OpenAI-compatible endpoints) with automatic fallback.
- **Native Linux integration** via `AT-SPI2` (`paradox/apps/atspi_bridge.py`), `MPRIS` media control, PipeWire AEC (`paradox/voice/aec.py`), and Wayland/X11 screen/input bridges.
- **Sandboxed execution** with AST-validated Blender `bpy` scripts, home-scoped file tools, and confirmation-gated outbound actions.

---

## Key Features & Implementation Status

### Fully Implemented
- **Holographic Web HUD & Desktop Applets**: FastAPI static UI (`paradox/server/static/`), WebSocket live telemetry/state stream, floating QML orb (`paradox/desktop/floating_orb.py`), system tray applet, and Circle-to-Search overlay (`paradox/desktop/circle_overlay.py`).
- **Multi-Provider AI Brain & Planner**: `ModelRouter` (`paradox/ai/router.py`), adaptive personality & language modes (`English`, `Tamil`, `Tanglish` in `paradox/ai/personality.py`), DAG planner & failure replanner (`paradox/planner/engine.py`).
- **167-Tool Ecosystem**: Registered across 23 modules in `paradox/tools/` covering files, apps, deep UI inspection (`AT-SPI2`), web search/Playwright browser, PDF/PPTX/chart/web builders, reminders, routines, calendar (`icalendar`), clipboard, and MCP servers (`paradox/mcp/client.py`).
- **WhatsApp Web Bridge & 5-Min Monitor**: Persistent Playwright session (`paradox/whatsapp/bridge.py`) for `WHATSAPP_STATUS`, `WHATSAPP_FIND`, `WHATSAPP_READ`, `WHATSAPP_DIGEST`, confirmation-gated `WHATSAPP_SEND`, and background polling (`WHATSAPP_MONITOR_START` / `STOP` in `paradox/server/app.py`).
- **Blender 3D Studio & Asset Pipeline**:
  - `BLENDER_SEARCH_ASSET` & `BLENDER_IMPORT_ASSET`: Searches 522+ free CC0 PolyHaven 3D models (`paradox/blender/assets.py`) and renders them in Blender Cycles.
  - `BLENDER_GENERATE_3D`: Text-to-3D `.glb` pipeline supporting **Tripo3D API**, **Meshy v2 API**, and free ZeroGPU fallback (`FLUX.1-schnell` / `Z-Image-Turbo` / `FLUX.1-merged` -> `Hunyuan3D-2` / `TripoSG`).
  - `BLENDER_CREATE` & `BLENDER_RENDER_PREVIEW`: AST-validated `bpy` modeling (`paradox/blender/bridge.py`).

### Partially Implemented / Setup-Dependent (`PENDING_FEATURES.md`)
- **Android ADB Bridge (`paradox/tools/phone_tools.py`)**: Tool code (`PHONE_LIST`, `PHONE_SCREENSHOT`, `PHONE_OPEN_APP`) is implemented; requires installing `android-tools-adb` and enabling USB/Wireless debugging on the phone.
- **Blender Live Window Bridge (`BLENDER_LIVE`)**: Code and add-on (`paradox/blender/paradox_blender_addon.py`) are implemented; requires running `BLENDER_INSTALL_ADDON` and enabling the add-on inside Blender GUI.
- **External Google Calendar Feed**: Local `~/.paradox/calendar.ics` works out of the box; remote feed sync requires setting `CALENDAR_ICS_URL` in `~/.paradox/.env`.

---

## System Architecture

PARADOX uses a **Modular Monolith + Client-Server** architecture centered on a single `FastAPI` + `uvicorn` process (`paradox/server/app.py`) with async background tickers.

### Overall System Architecture

```mermaid
flowchart TD
    subgraph ClientLayer["Client & Desktop Interfaces"]
        HUD["Web HUD (HTML/CSS/JS + WebSocket)"]
        Orb["Floating Orb / System Tray (paradox/desktop/)"]
    end

    subgraph ServerLayer["FastAPI Backend (paradox/server/app.py)"]
        HTTP["REST Endpoints (/api/*)"]
        WS["WebSocket Hub (/ws)"]
        Ticker["Background Ticker (Reminders, Routines, WhatsApp Monitor)"]
    end

    subgraph CoreLayer["Cognitive & Orchestration Core"]
        Convo["Conversation Manager (paradox/memory/context.py)"]
        Router["ModelRouter (paradox/ai/router.py)"]
        Planner["DAG Planner (paradox/planner/engine.py)"]
        Registry["ToolRegistry - 167 Tools (paradox/tools/)"]
    end

    subgraph StorageLayer["Local OS Storage (~/.paradox/)"]
        DB[("SQLite + FTS5 (memory.db)")]
        Env["OS-Local Secrets (~/.paradox/.env, chmod 600)"]
        WAProf["Playwright Profile (whatsapp_profile/)"]
    end

    subgraph ExternalLayer["External APIs & Local Subsystems"]
        LLMs["Gemini / NVIDIA NIM / Groq / Custom LLM"]
        LinuxOS["Linux Desktop (AT-SPI2, MPRIS, PipeWire, Screen/Input)"]
        Blender["Blender Cycles + PolyHaven + Tripo3D/Meshy/HF"]
        WA["WhatsApp Web (Playwright)"]
    end

    HUD <--> HTTP
    HUD <--> WS
    Orb --> HTTP
    HTTP --> Convo
    WS --> Convo
    Ticker --> Convo
    Ticker --> WA
    Convo <--> DB
    Convo --> Router
    Router --> LLMs
    Convo --> Planner
    Planner --> Registry
    Registry --> LinuxOS
    Registry --> Blender
    Registry --> WA
    WA --> WAProf
    Env --> Router
    Env --> Registry
```

### AI Routing & Tool Execution Architecture

```mermaid
flowchart LR
    Prompt["User Prompt + System Prompt (personality.py)"] --> Router["ModelRouter"]
    Router --> Primary["Primary Provider (Gemini)"]
    Primary -- "HTTP 429 / Timeout / Error" --> Fallback["Fallback Provider (NVIDIA NIM / Groq / Custom)"]
    Primary --> Parse["Tool Call Parser"]
    Fallback --> Parse
    Parse --> Gate{"Requires Confirmation?"}
    Gate -- "Yes (Send/Delete/Power)" --> Confirm["Pause & Prompt User (/api/tasks/confirm)"]
    Gate -- "No" --> Exec["Execute Tool (ToolRegistry)"]
    Confirm -- "Approved" --> Exec
    Exec --> Audit["SQLite audit_log + Response Stream"]
```

### Data Flow & Sequence Diagrams

#### 1. Chat & Tool Execution Workflow

```mermaid
sequenceDiagram
    actor User
    participant HUD as Web HUD
    participant Server as FastAPI (/api/chat/stream)
    participant Convo as ConversationManager
    participant LLM as ModelRouter (Gemini/NVIDIA)
    participant Tools as ToolRegistry
    participant DB as SQLite (memory.db)

    User->>HUD: Submit prompt
    HUD->>Server: POST /api/chat/stream
    Server->>Convo: process_turn(prompt)
    Convo->>DB: Load recent history & FTS5 memories
    Convo->>LLM: stream_chat(messages + tool_specs)
    LLM-->>Convo: Tool call(s) or text delta
    opt Tool call requested
        Convo->>Tools: execute(tool_name, args)
        Tools-->>Convo: ToolResult(ok, summary, data)
        Convo->>DB: Insert audit_log entry
        Convo->>LLM: Synthesize final response
    end
    Convo->>DB: Save conversation_history
    Server-->>HUD: SSE stream + artifact chips
```

#### 2. Background WhatsApp Monitor Workflow

```mermaid
sequenceDiagram
    participant Ticker as _reminder_ticker (10s loop)
    participant DB as SQLite (preferences)
    participant WA as WhatsAppBridge (Playwright)
    participant Hub as WebSocket Hub
    participant OS as Linux notify-send

    loop Every 10 seconds
        Ticker->>DB: list_memories("preferences")
        alt wa_monitor_enabled == "true" and interval elapsed
            Ticker->>WA: get_status(connect_if_needed=False)
            WA-->>Ticker: connected: true
            Ticker->>WA: read_chat(limit=8)
            WA-->>Ticker: Recent chat previews
            opt New message preview detected
                Ticker->>Hub: broadcast("system_alert", kind="whatsapp")
                Ticker->>OS: notify-send "PARADOX WhatsApp"
            end
        end
    end
```

---

## Technology Stack

Verified from `requirements.txt`, `pyproject.toml`, `Dockerfile`, and source imports:

| Category | Technology | Actual Purpose in Project |
| :--- | :--- | :--- |
| **Backend & API** | `FastAPI`, `uvicorn[standard]`, `Pydantic` | Async HTTP REST API, SSE streaming, WebSocket hub (`paradox/server/app.py`) |
| **HTTP Clients** | `httpx`, `requests` | Async/sync calls to Gemini, NVIDIA, Groq, PolyHaven, Tripo3D, Meshy, HF Spaces |
| **Database** | `sqlite3` (stdlib) + `FTS5` | Persistent memory, chat history, reminders, routines, macros, audit logs (`paradox/memory/store.py`) |
| **AI / LLM Providers** | Gemini REST/SSE, NVIDIA NIM, Groq, Custom OpenAI-compatible | Chat, tool calling, image/video analysis (`paradox/ai/`) |
| **Voice I/O** | `faster-whisper`, `edge-tts`, `PipeWire` | Local speech-to-text, text-to-speech, acoustic echo cancellation (`paradox/voice/`) |
| **Browser & WhatsApp** | `playwright`, `beautifulsoup4`, `ddgs` | Interactive/headless browser, WhatsApp Web bridge, web search (`paradox/whatsapp/`, `paradox/research/`) |
| **Vision & Desktop** | `mss`, `opencv-python-headless`, `pillow`, `pytesseract`, `psutil`, `AT-SPI2` | Screen capture, camera, OCR, telemetry, Linux window/UI automation (`paradox/vision/`, `paradox/apps/`) |
| **Document & Media** | `pypdf`, `python-docx`, `reportlab`, `python-pptx`, `youtube-transcript-api`, `icalendar` | PDF/DOCX/PPTX creation, YouTube study extraction, `.ics` calendar (`paradox/research/`, `paradox/tools/`) |
| **3D Studio** | `Blender` (`/snap/bin/blender`), PolyHaven API, Tripo3D/Meshy/Hunyuan3D-2 | Cycles rendering, CC0 `.gltf` import, Text-to-3D `.glb` generation (`paradox/blender/`) |
| **CLI & Testing** | `cli-anything-hub`, `pytest` | Dynamic CLI app discovery (`paradox/apps/cli_anything.py`), automated unit testing (`tests/`) |

---

## Project Directory Structure

```text
paradox-hackathon/
├── .env.example              # Safe environment variable template (no real keys)
├── .gitignore                # Excludes .venv, .env, *.db, caches, logs
├── CLOUD_DEPLOY.md           # Docker / Render / Railway deployment instructions
├── Dockerfile                # Python 3.12-slim container image
├── PENDING_FEATURES.md       # Optional system setups (ADB, Blender add-on, ICS URL)
├── README.md                 # Project documentation
├── docker-compose.yml        # Container service + persistent /root/.paradox volume
├── launch_paradox.sh          # Portable launcher (starts uvicorn + opens Chrome/browser)
├── pyproject.toml            # Project metadata & pytest configuration
├── requirements.txt          # Python dependencies
├── docs/
│   ├── API_AND_SECURITY.md   # Env vars, personal data isolation, new API guide
│   └── DEVELOPMENT_EVOLUTION.md # Day-by-day build timeline & evaluation metrics
├── paradox/
│   ├── ai/                   # ModelRouter, Gemini/NVIDIA/Groq/Custom providers, personality
│   ├── apps/                 # AT-SPI2 desktop bridge, MPRIS media, CLI-Anything bridge
│   ├── blender/              # bpy studio wrapper, PolyHaven & AI 3D (.glb) pipeline, live add-on
│   ├── desktop/              # Floating orb (QML), system tray applet, Circle-to-Search overlay
│   ├── knowledge/            # Domain playbooks
│   ├── mcp/                  # MCP client bridge
│   ├── memory/               # SQLite + FTS5 store & conversation context manager
│   ├── planner/              # Multi-step DAG planner & replanner
│   ├── research/             # Browser automation, web/PDF/PPTX/chart/image builders, visual QA
│   ├── server/               # FastAPI app, WebSocket hub, static HUD (index.html, app.js, styles.css)
│   ├── skills/               # 12 built-in Markdown skills + loader
│   ├── system/               # Telemetry, reminders, routines, emergency/cognitive heartbeat
│   ├── tools/                # 23 tool modules registering 167 tools
│   ├── vision/               # Screen/camera capture, Circle-to-Search, Wayland/X11 input
│   ├── voice/                # STT, TTS, wake word, PipeWire AEC, voice manager
│   ├── whatsapp/             # Persistent Playwright WhatsApp Web bridge
│   ├── config.py             # Paths, Settings dataclass, OS-local .env loader
│   └── plugins.py            # Plugin registry
└── tests/                    # 32 pytest modules (115 unit tests)
```

---

## Core Modules

- **`paradox/config.py`**: Resolves `DATA_DIR` (`~/.paradox` or `PARADOX_DATA_DIR`), loads `.env` files, and persists `settings.json`.
- **`paradox/server/app.py`**: Initializes `MemoryStore`, `ModelRouter`, `ToolRegistry`, `WhatsAppBridge`, `ConversationManager`, and background loops (`_telemetry_ticker`, `_reminder_ticker`).
- **`paradox/ai/router.py`**: Routes streaming/non-streaming chat and vision requests with automatic provider fallback.
- **`paradox/tools/__init__.py`**: Registers all 167 tools and redacts sensitive token patterns in tool outputs.
- **`paradox/blender/assets.py`**: Implements `search_polyhaven_models`, `import_polyhaven_model`, and `generate_ai_3d_model`.

---

## Database Architecture

PARADOX uses a single local SQLite database (`~/.paradox/memory.db`) managed by `MemoryStore` (`paradox/memory/store.py`) with 9 tables plus an `FTS5` virtual table (`memories_fts`) synced via triggers:

```mermaid
erDiagram
    memories {
        INTEGER id PK
        TEXT category
        TEXT key
        TEXT value
        TEXT updated_at
    }
    conversation_history {
        INTEGER id PK
        TEXT role
        TEXT content
        TEXT language
        TEXT metadata_json
        TEXT timestamp
    }
    reminders {
        INTEGER id PK
        TEXT title
        TEXT due_at
        TEXT status
        TEXT created_at
    }
    routines {
        INTEGER id PK
        TEXT name UK
        TEXT time_hhmm
        TEXT task_prompt
        TEXT days
        INTEGER enabled
        TEXT last_run_date
        TEXT created_at
    }
    macros {
        INTEGER id PK
        TEXT name UK
        TEXT description
        TEXT steps_json
        INTEGER run_count
        TEXT created_at
        TEXT last_run_at
    }
    audit_log {
        INTEGER id PK
        TEXT tool_name
        TEXT category
        INTEGER ok
        TEXT summary
        TEXT args_json
        TEXT timestamp
    }
    app_usage {
        TEXT app_name PK
        INTEGER launch_count
        TEXT last_used
    }
    open_loops {
        INTEGER id PK
        TEXT topic
        TEXT context
        INTEGER importance
        TEXT status
        TEXT created_at
        TEXT follow_up_after
        TEXT closed_at
    }
    episodes {
        INTEGER id PK
        TEXT summary
        INTEGER importance
        TEXT kind
        TEXT created_at
    }
```

- `memories` has `UNIQUE(category, key)` and powers `memories_fts` (`FTS5`) via `memories_ai`, `memories_ad`, and `memories_au` triggers.

---

## API Documentation

### Authentication Model (`paradox/server/app.py`)
- **Localhost default**: When `PARADOX_API_TOKEN` is unset, or when `PARADOX_AUTH_ALLOW_LOCALHOST=1` (default) and the client is `127.0.0.1` / `::1` / `localhost`, requests are allowed locally.
- **Token auth**: When `PARADOX_API_TOKEN` is set, non-localhost requests must supply `Authorization: Bearer <token>`, `?token=<token>`, or a `paradox_token` cookie (verified with `hmac.compare_digest`).

### Key HTTP & WebSocket Endpoints

| Method | Endpoint | Purpose | Auth |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/health` | Server status, phase, tool count, active models | Local / Token |
| `GET` | `/api/telemetry` | Live CPU, RAM, disk, battery, network stats | Local / Token |
| `GET` | `/api/models` | Available AI providers and active model selection | Local / Token |
| `POST` | `/api/models/select` | Switch primary/fallback/vision models | Local / Token |
| `GET` / `PUT` | `/api/settings` | Read or update temperature, verbosity, personality, theme, voice | Local / Token |
| `POST` | `/api/chat` | Non-streaming chat turn | Local / Token |
| `POST` | `/api/chat/stream` | SSE streaming chat turn with live tool events | Local / Token |
| `POST` | `/api/chat/upload` | Upload image/file attachment for multimodal analysis | Local / Token |
| `GET` / `DELETE` | `/api/history` | Fetch or clear conversation history | Local / Token |
| `GET` / `POST` | `/api/memories` | List or create long-term memories | Local / Token |
| `PUT` / `DELETE` | `/api/memories/{memory_id}` | Update or delete a memory entry | Local / Token |
| `GET` | `/api/tools` | List all registered tools and metadata | Local / Token |
| `GET` / `POST` / `DELETE` | `/api/reminders` | Manage due reminders | Local / Token |
| `GET` / `DELETE` | `/api/routines` | List or delete scheduled routines | Local / Token |
| `GET` / `POST` / `DELETE` | `/api/macros` | List, create, run, or delete desktop macros | Local / Token |
| `GET` | `/api/audit` | Retrieve tool execution audit log | Local / Token |
| `GET` | `/api/whatsapp/status` | Check WhatsApp Web bridge connection state | Local / Token |
| `POST` | `/api/whatsapp/connect` | Start Playwright WhatsApp Web bridge / QR flow | Local / Token |
| `POST` | `/api/whatsapp/disconnect` | Close WhatsApp Web bridge | Local / Token |
| `GET` | `/api/whatsapp/contacts` | Search WhatsApp contacts | Local / Token |
| `GET` | `/api/vision/artifact/{kind}/{filename}` | Serve generated Blender/vision/chart artifacts | Local / Token |
| `POST` | `/api/tasks/confirm` | Approve or reject confirmation-gated tool calls | Local / Token |
| `WS` | `/ws` | Real-time bidirectional events (state, alerts, TTS, telemetry) | Local / Token |

Full route definitions are in [`paradox/server/app.py`](paradox/server/app.py).

---

## Installation and Setup

### Prerequisites
- Linux (tested on Ubuntu/GNOME; Python `>=3.11`)
- Optional system tools for full features: `ffmpeg`, `blender` (`/snap/bin/blender`), `tesseract-ocr`, `libnotify-bin` (`notify-send`), Playwright Chromium (`playwright install chromium`), `android-tools-adb` (for phone bridge).

### Clone & Install

```bash
git clone https://github.com/llogith2008/paradox.git
cd paradox
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### OS-Local Secret Configuration

Never commit `.env` files to Git. Store secrets strictly on your local machine:

```bash
mkdir -p ~/.paradox
chmod 700 ~/.paradox
cp .env.example ~/.paradox/.env
chmod 600 ~/.paradox/.env
```

Edit `~/.paradox/.env` and add your `GEMINI_API_KEY` (and any optional keys).

---

## Environment Variables

| Variable | Purpose | Required |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | Primary Gemini LLM, streaming, and visual QA | **Yes** |
| `NVIDIA_API_KEY` | NVIDIA NIM fallback LLM and vision models | No |
| `GROQ_API_KEY` | Groq LLM provider | No |
| `HF_TOKEN` | HuggingFace inference / ZeroGPU auth (`FLUX`, `Hunyuan3D-2`) | No |
| `TRIPO_API_KEY` | Dedicated Tripo3D Text-to-3D `.glb` API | No |
| `MESHY_API_KEY` | Dedicated Meshy v2 Text-to-3D `.glb` API | No |
| `CARTESIA_API_KEY` | Cartesia low-latency TTS | No |
| `APEX_MIND_API_KEY`, `APEX_MIND_BASE_URL`, `APEX_MIND_MODEL` | Custom OpenAI-compatible model endpoint | No |
| `EMAIL_ADDRESS`, `EMAIL_APP_PASSWORD`, `EMAIL_IMAP_HOST`, `EMAIL_SMTP_HOST` | IMAP/SMTP email integration | No |
| `PARADOX_API_TOKEN` | Bearer token for non-localhost API/WS access | No |
| `PARADOX_AUTH_ALLOW_LOCALHOST` | Allow passwordless localhost access (`1` default, `0` to enforce token) | No |
| `PARADOX_DATA_DIR` | Override `~/.paradox` storage directory | No |
| `PARADOX_PORT` | HTTP/WebSocket port (default `8765`) | No |

---

## Running the Application

Start both the backend server and desktop/browser UI with the included launcher:

```bash
./launch_paradox.sh
```

Or run the FastAPI server directly and open `http://127.0.0.1:8765`:

```bash
.venv/bin/uvicorn paradox.server.app:app --host 127.0.0.1 --port 8765
```

---

## Docker & Deployment

Verified container files (`Dockerfile`, `docker-compose.yml`, `CLOUD_DEPLOY.md`) are included:

```bash
docker compose up --build -d
```

- Exposes port `8765` (`uvicorn paradox.server.app:app --host 0.0.0.0 --port ${PORT:-8765}`).
- Persists `/root/.paradox` via the `paradox_data` Docker volume.
- Note: Linux-specific desktop features (`AT-SPI2`, PipeWire AEC, local Blender GUI) require a host Linux desktop session rather than a headless container.

---

## Security and Reliability

### Existing Protections
- **OS-Local Secrets**: `~/.paradox/.env` (`chmod 600`) is outside the repository and gitignored.
- **Secret Redaction**: `MemoryStore._validate_memory_entry` blocks saving API keys (`AIza...`, `nvapi-...`, `sk-...`, `ghp_...`) into long-term memory; `paradox/tools/__init__.py` redacts secret tokens from tool outputs.
- **Path & Script Sandboxing**: `file_tools.py` restricts file operations to `$HOME` and blocks `.ssh`, `.gnupg`, `.pki`, `.aws`, `.env`, `shadow`, `passwd`; `validate_blender_script()` AST-blocks `os`, `subprocess`, `shutil`, `sys`, `eval`, `exec`, `open`.
- **Confirmation Gates**: `WHATSAPP_SEND`, `EMAIL_SEND`, `ROUTINE_DELETE`, `BLENDER_INSTALL_ADDON`, and destructive/system actions require explicit user confirmation.
- **Constant-Time Token Comparison**: Remote API auth uses `hmac.compare_digest`.

### Known Security & Reliability Gaps (Recommendations)
- **No per-IP rate limiting** on FastAPI endpoints (recommended if exposed beyond localhost).
- **Localhost bypass enabled by default** (`PARADOX_AUTH_ALLOW_LOCALHOST=1`): set to `0` with a strong `PARADOX_API_TOKEN` when deploying on shared hosts or networks.
- **Free ZeroGPU external quotas**: Without `TRIPO_API_KEY` or `MESHY_API_KEY`, `BLENDER_GENERATE_3D` relies on public HuggingFace ZeroGPU Spaces which enforce burst/daily limits.

---

## Testing

Run the full automated unit test suite (32 test files covering config, memory, routing, tools, planner, WhatsApp bridge, Blender, voice, vision, and server APIs):

```bash
.venv/bin/pytest -q --tb=short
```

**Observed result on this repository:** `115 passed in 39.00s`.

**Testing Coverage Note:** Unit tests mock external LLM, Playwright, and network APIs; live end-to-end behavior against external services (Gemini, HuggingFace ZeroGPU, WhatsApp Web) depends on valid runtime credentials and network availability.

---

## Known Limitations & Future Enhancements

- **WhatsApp Calling on Linux**: Meta does not ship a native calling-enabled WhatsApp Desktop app for Linux, and WhatsApp Web does not support VoIP calls in-browser. Outbound calling requires routing through an Android device via `ADB` (`phone_tools.py`).
- **Local GPU**: Systems without a dedicated NVIDIA GPU rely on cloud APIs for Text-to-3D (`Tripo3D`, `Meshy`, or HuggingFace ZeroGPU) and cloud LLMs.
- **Future Enhancements**: Gemini Live bidirectional WebSocket audio streaming, Telegram Bot remote control, and automated Playwright E2E CI tests.

---

## Contribution Guidelines

1. Fork the repository and create a feature branch.
2. Keep all secrets in `~/.paradox/.env` — never commit `.env`, `.db`, or personal session files.
3. Add unit tests under `tests/` for any new tools or providers and verify `.venv/bin/pytest -q` passes before opening a pull request.

---

## License

Not specified (no `LICENSE` file is currently present in the repository).

---

## Additional Documentation

- [API Integrations, Personal Data & OS Security](docs/API_AND_SECURITY.md)
- [Development Evolution & Evaluation Report](docs/DEVELOPMENT_EVOLUTION.md)
- [Cloud Deployment Guide](CLOUD_DEPLOY.md)

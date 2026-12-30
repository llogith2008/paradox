# P.A.R.A.D.O.X — Personal AI Operating System & Encrypted Desktop Companion

A modular-monolith, **Cloud Brain + Paired Laptop Body** personal AI assistant built with a **Python 3.11+ FastAPI backend** (`181` registered tools, multi-provider LLM routing, multi-agent DAG orchestration, full-duplex frame-delta perception, SQLite `FTS5` memory, Playwright/WhatsApp, Blender 3D) and a **cross-platform Rust desktop companion** (`paradox-ui` / `paradox-node`) communicating over the end-to-end encrypted **`pnp/1`** protocol (mutual Ed25519 + X25519 + HKDF-SHA256 + ChaCha20-Poly1305).

---

## Table of Contents

- [Project Overview](#project-overview)
- [Problem Statement](#problem-statement)
- [Solution](#solution)
- [Key Features](#key-features)
- [System Architecture](#system-architecture)
  - [Complete Architecture Diagram](#complete-architecture-diagram)
  - [Individual Component Architecture](#individual-component-architecture)
  - [Data Flow and Sequence Diagrams](#data-flow-and-sequence-diagrams)
- [Technology Stack](#technology-stack)
- [Project Directory Structure](#project-directory-structure)
- [Core Modules](#core-modules)
- [Database Architecture](#database-architecture)
- [API Documentation](#api-documentation)
- [Installation and Setup](#installation-and-setup)
- [Environment Variables](#environment-variables)
- [Running the Application](#running-the-application)
- [Docker Configuration](#docker-configuration)
- [Deployment](#deployment)
- [Security and Reliability](#security-and-reliability)
- [Testing and Evaluation](#testing-and-evaluation)
- [Limitations](#limitations)
- [Future Enhancements](#future-enhancements)
- [Contribution Guidelines](#contribution-guidelines)
- [License](#license)
- [Acknowledgements and Additional Documentation](#acknowledgements-and-additional-documentation)

---

## Project Overview

PARADOX (`paradox-linux` v`0.1.0` in [`pyproject.toml`](pyproject.toml); FastAPI server v`2.0.0` in [`paradox/server/app.py`](paradox/server/app.py); Rust workspace v`0.1.0` in [`desktop-rust/Cargo.toml`](desktop-rust/Cargo.toml)) is a local-first and cloud-hostable personal AI assistant designed for Linux desktops and paired Windows/Linux laptops.

It combines:
- **Multi-provider AI brain** (`Gemini`, `NVIDIA NIM`, `Groq`, custom OpenAI-compatible `Apex Mind`, and official `Antigravity` `agy` CLI streaming) with EWMA latency tracking and circuit-breaker fallback.
- **181-tool execution registry** across 23 categories covering desktop automation, files, web/Playwright, WhatsApp Web, email, calendar, study tools, PDF/PPTX/chart/web generation, MCP servers, CLI-Anything Hub, Android ADB, remote node control, and Blender 3D.
- **Cross-platform Rust companion (`desktop-rust/`)** with an `eframe`/`egui` desktop deck, Skydive-style floating chat bar / adaptive Orb, always-on VAD voice capture, click-through cursor overlay (`WDA_EXCLUDEFROMCAPTURE` on Windows), and encrypted `pnp/1` WebSocket transport.
- **Multi-agent DAG orchestrator v2** with Kahn topological wave scheduling, context isolation, blackboard artifacts, worktree patch capture, cooperative mid-run steering, and optional adversarial verification.
- **Full-duplex perception & hybrid grounding** featuring tile-diff `FrameDeltaStream`, `ObservationSpine` context folding, `AT-SPI2` → local Tesseract OCR → 2-pass zoom VLM grounding, and optional remote `FlashCUA` / `SpecialistGrounder` adapters.
- **Single-owner security** backed by Argon2id password hashing, TOTP 2FA with replay rejection, Ed25519 `p1.*` session tokens with refresh-token rotation, `SafetyProbe` pre-execution gating, and confirmation-gated tools.

---

## Problem Statement

Most personal AI assistants fall short in four areas:
1. **Chat-only or single-machine coupling**: They cannot safely keep the reasoning server running in the cloud while executing mouse, keyboard, app, clipboard, and file actions on the user's actual Windows or Linux laptop.
2. **Slow, token-heavy computer-use loops**: Naive screenshot polling uploads full PNGs on every turn and relies exclusively on remote VLMs for every click, causing high latency, wasted tokens, and poor precision on small UI controls.
3. **Weak authentication and unsafe tool execution**: Exposed assistant servers often lack mutual device authentication, refresh-token rotation, E2EE screen/audio streaming, or deterministic pre-execution blocks for destructive commands.
4. **Fragile single-provider routing & memory**: Rate limits (`HTTP 429`), transient `5xx` errors, or bloated transcripts stall multi-step tasks without persistent local memory or automatic failover.

---

## Solution

PARADOX adopts a **Modular Monolith + Client-Server + E2EE Remote Node** architecture:
- **Cloud Brain + Paired Laptop Body (`pnp/1`)**: When a laptop is paired, `NodeBridgeManager` routes desktop actions (cursor, keyboard, scroll, screen, apps, URLs, clipboard, files) over an encrypted binary WebSocket (`/ws/node`) to the user's machine—never to the cloud VM.
- **Skydive-inspired efficiency**: `FrameDeltaStream` skips unchanged frames and sends changed-region ROI deltas; `ContextFolder` / `ObservationSpine` compacts older observations; `ProviderHealthTracker` circuit-breaks failing models; `SafetyProbe` evaluates risky payloads in microseconds.
- **Hybrid System-1 / System-2 grounding**: Resolves targets via `AT-SPI2` accessibility trees and local Tesseract OCR at zero LLM tokens before escalating to optional `SpecialistGrounder` (`UI-TARS-7B`/OpenAI-compatible) or 2-pass zoom VLM grounding with ROI diff verification.
- **Native OS integration & sandboxing**: Supports Linux (`AT-SPI2`, `MPRIS`, `PipeWire` AEC, X11/Wayland) and Windows (`Win32` DPI awareness v2, `ShellExecuteW`/PowerShell app launching, `SetWindowDisplayAffinity(WDA_EXCLUDEFROMCAPTURE)`), plus AST-validated Blender `bpy` scripts and 24 confirmation-gated tools.

---

## Key Features

### Fully Implemented
- **Multi-Provider ModelRouter & Circuit Breaker** ([`paradox/ai/router.py`](paradox/ai/router.py), [`paradox/ai/circuit_breaker.py`](paradox/ai/circuit_breaker.py)): Supports `gemini`, `nvidia`, `groq`, `apex_mind`, and `antigravity` (`agy -p` streaming via [`paradox/ai/antigravity_provider.py`](paradox/ai/antigravity_provider.py)) with EWMA latency tracking and automatic cooldown failover.
- **181-Tool Registry & 15 Built-in Skills** ([`paradox/tools/__init__.py`](paradox/tools/__init__.py), [`paradox/skills/`](paradox/skills/)): 24 tool modules (plus `base.py` and `safety_probe.py`) registering 181 tools across 23 categories, including 24 confirmation-gated tools and 11 `NODE_*` remote execution tools, plus secret redaction on audit logs.
- **Cross-Platform Rust Companion (`desktop-rust/`)**: Five crates (`paradox-proto`, `paradox-crypto`, `paradox-platform`, `paradox-node`, `paradox-ui`) providing:
  - Encrypted local profile vault (`Argon2id` + `ChaCha20-Poly1305` with atomic `0600` writes).
  - Headless daemon CLI (`paradox-node self-test | pair | connect`).
  - Native `eframe`/`egui` GUI (`paradox-ui`) with Sign-In/Bootstrap, Deck/Devices/Security tabs, Skydive-style floating chat bar / adaptive Orb mode, always-on VAD mic capture, encrypted `MSG_AUDIO` voice streaming, and click-through floating cursor overlay (Win32 layered topmost window with `WDA_EXCLUDEFROMCAPTURE` and DPI awareness v2).
- **Owner Auth, TOTP 2FA & `pnp/1` E2EE Node Bridge** ([`paradox/server/auth.py`](paradox/server/auth.py), [`paradox/server/node_crypto.py`](paradox/server/node_crypto.py), [`paradox/server/node_bridge.py`](paradox/server/node_bridge.py)): Single-owner Argon2id accounts, encrypted TOTP secrets with step-replay rejection, Ed25519 `p1.*` access tokens (15-min TTL) + rotating SHA-256-hashed refresh tokens (7-day TTL, reuse revokes session), sliding-window login/refresh/TOTP rate limiting, and mutual Ed25519 + X25519 + HKDF-SHA256 + ChaCha20-Poly1305 WebSocket transport (`/ws/node`) carrying `MSG_JSON`, `MSG_DELTA`, and `MSG_AUDIO`.
- **Multi-Agent DAG Orchestrator v2** ([`paradox/orchestrator/engine.py`](paradox/orchestrator/engine.py)): Kahn topological wave scheduling with cycle rejection, bounded concurrency, context isolation, shared blackboard, `forward_message` direct handoff, cooperative mid-run steering & cancellation, stall/budget guards, git worktree patch capture, and optional adversarial verifier.
- **Full-Duplex Perception & Hybrid Grounding** ([`paradox/runtime/duplex.py`](paradox/runtime/duplex.py), [`paradox/vision/frame_delta.py`](paradox/vision/frame_delta.py), [`paradox/vision/grounding.py`](paradox/vision/grounding.py), [`paradox/tools/vision_tools.py`](paradox/tools/vision_tools.py)): `FrameDeltaStream` perceptual dHash + 16x16 grid tile diffing, `ObservationSpine` digest recall, barge-in interruption, `AT-SPI2` → OCR → VLM grounding ladder, and 2-pass zoom crop refinement with ROI pixel-diff verification.
- **Voice Pipeline (STT / TTS / AEC / Wake Word)** ([`paradox/voice/`](paradox/voice/), [`paradox/server/app.py`](paradox/server/app.py)): Gemini native audio STT (when configured) with offline `faster-whisper` (`int8` CPU) fallback, `PyAV` 16 kHz mono decoding, quiet-mic normalization, hallucination cleanup, `edge-tts` + optional `Cartesia` / `Piper` offline TTS, PipeWire AEC, and always-on VAD on the Rust companion.
- **Web HUD & Linux Desktop Applets** ([`paradox/server/static/`](paradox/server/static/), [`paradox/desktop/`](paradox/desktop/)): FastAPI static HUD with WebSocket updates, built-in `/aim-trainer` latency target, QML floating orb, system tray applet, and Circle-to-Search overlay.
- **WhatsApp Web Bridge & Background Monitor** ([`paradox/whatsapp/bridge.py`](paradox/whatsapp/bridge.py)): Persistent Playwright Chromium profile supporting `WHATSAPP_STATUS`, `WHATSAPP_FIND`, `WHATSAPP_READ`, `WHATSAPP_DIGEST`, confirmation-gated `WHATSAPP_SEND`, and periodic background monitoring via `_reminder_ticker()` with `notify-send` and WebSocket alerts.
- **Blender 3D Studio & Research/Document Builders** ([`paradox/blender/`](paradox/blender/), [`paradox/research/`](paradox/research/)): CC0 PolyHaven 3D asset search/import (522+ models), Text-to-3D `.glb` pipeline (`Tripo3D`, `Meshy v2`, and HuggingFace ZeroGPU fallback `FLUX` → `Hunyuan3D-2` / `TripoSG`), AST-validated `bpy` execution, Playwright/CDP browsing, SSRF-checked web research, PDF/DOCX/PPTX builders, YouTube study extraction, and pure-Pillow fallback chart rendering.
- **Persistent SQLite Memory & Eval Suite** ([`paradox/memory/store.py`](paradox/memory/store.py), [`evals/`](evals/)): WAL-mode SQLite store with `FTS5` search, open loops, episodes, routines, macros, reminders, audit logs, plus automated evaluation runners (`evals.run_evals`, `evals.e2ee_bridge_eval`, `evals.osworld_tasks`, `evals.model_api_eval`).

### Partially Implemented / Optional Setup-Dependent
See [`PENDING_FEATURES.md`](PENDING_FEATURES.md) for host-only activations:
- **Remote FlashCUA GPU Worker & Specialist Grounder** ([`paradox/ai/flashcua_adapter.py`](paradox/ai/flashcua_adapter.py), [`paradox/vision/specialist_grounder.py`](paradox/vision/specialist_grounder.py)): Client adapters and `/api/flashcua/*` routes are implemented; requires hosting a compatible OpenAI-streaming VLM server and setting `FLASHCUA_BASE_URL` / `GROUNDING_BASE_URL` (see [`docs/FLASHCUA_WORKER_DEPLOY.md`](docs/FLASHCUA_WORKER_DEPLOY.md)).
- **Android ADB Bridge** ([`paradox/tools/phone_tools.py`](paradox/tools/phone_tools.py)): 9 `PHONE_*` tools are implemented; requires host `adb` (`android-tools-adb`) and USB/Wireless debugging on the device.
- **Blender Live Window Bridge** ([`paradox/blender/paradox_blender_addon.py`](paradox/blender/paradox_blender_addon.py)): Requires installing the add-on via `BLENDER_INSTALL_ADDON` and enabling it in Blender GUI preferences.
- **Google Calendar Remote ICS Feed**: Local `~/.paradox/calendar.ics` works out of the box; read sync with an external feed requires `CALENDAR_ICS_URL`.
- **Apex Mind Custom Model Endpoint**: [`paradox/ai/custom_provider.py`](paradox/ai/custom_provider.py) and Colab/distillation scripts ([`scripts/`](scripts/)) are implemented; requires deploying the model and setting `APEX_MIND_BASE_URL` / `APEX_MIND_API_KEY`.
- **PipeWire Echo Filter & Global Hotkey**: Linux desktop session features (`AUDIO_ECHO_FILTER`, `HOTKEY_SETUP`) require a live desktop audio/windowing session.

---

## System Architecture

### Complete Architecture Diagram

```mermaid
flowchart TD
    subgraph ClientInterfaces["Client & Companion Layer"]
        WebHUD["Web HUD (paradox/server/static/)"]
        LinuxApplets["Linux Applets (Orb, Tray, Circle-to-Search)"]
        RustUI["Rust Desktop Companion (paradox-ui / eframe)"]
        RustCLI["Rust Headless Daemon (paradox-node CLI)"]
    end

    subgraph SecurityEdge["Auth & Encrypted Transport"]
        AuthMW["Auth Middleware (p1.* Ed25519 / PARADOX_API_TOKEN)"]
        PnpWS["pnp/1 E2EE WebSocket (/ws/node)"]
    end

    subgraph ServerCore["FastAPI Backend (paradox/server/app.py)"]
        REST["REST Routers (113 HTTP endpoints)"]
        WSHub["WebSocket Hub (/ws) & Duplex Stream (/ws/stream)"]
        Ticker["Background Tickers (Telemetry, Reminders, Routines, WA Monitor)"]
        AuthStoreMod["AuthStore (Argon2id, TOTP, Devices)"]
        NodeMgr["NodeBridgeManager (Remote Action Router)"]
    end

    subgraph CognitiveLayer["Cognitive, Planning & Execution Core"]
        Convo["ConversationManager & ContextFolder"]
        Router["ModelRouter + ProviderHealthTracker"]
        Orchestrator["MultiAgentOrchestrator (DAG Waves + Blackboard)"]
        Duplex["DuplexRuntime (FrameDeltaStream + ObservationSpine)"]
        Grounder["HybridGrounder (AT-SPI2 / OCR / VLM)"]
        Safety["SafetyProbe (Pre-Execution Gate)"]
        Registry["ToolRegistry (181 Tools, 24 Confirm-Gated)"]
    end

    subgraph Storage["Local Data Directory (PARADOX_DATA_DIR / ~/.paradox)"]
        DB[("SQLite WAL: memory.db (14 tables + memories_fts)")]
        Keys["0600 Secrets (.env, auth_master.key, node_host_ed25519.key)"]
        Vault["Rust Vault (Argon2id + ChaCha20-Poly1305)"]
        WAProf["Playwright Profile (whatsapp_profile/)"]
    end

    subgraph ExternalSubsystems["External APIs & Host Subsystems"]
        LLMs["Gemini / NVIDIA NIM / Groq / Apex Mind / Antigravity agy"]
        OptionalGPU["Optional FlashCUA Worker & SpecialistGrounder"]
        LocalOS["Host OS (Windows Win32 / Linux X11, Wayland, AT-SPI2, PipeWire)"]
        WA["WhatsApp Web (Playwright)"]
        Blender["Blender Cycles + PolyHaven / Tripo3D / Meshy / HF"]
        ADB["Optional Android ADB & MCP Servers"]
    end

    WebHUD <--> AuthMW
    LinuxApplets --> AuthMW
    RustUI <--> AuthMW
    RustUI <--> PnpWS
    RustCLI <--> PnpWS
    RustUI --> Vault
    RustCLI --> Vault
    RustUI --> LocalOS
    RustCLI --> LocalOS

    AuthMW <--> REST
    AuthMW <--> WSHub
    AuthMW --> AuthStoreMod
    PnpWS <--> NodeMgr

    REST --> Convo
    REST --> Orchestrator
    REST --> Duplex
    WSHub <--> Convo
    Ticker --> Convo
    Ticker --> WA

    Convo <--> DB
    AuthStoreMod <--> DB
    Keys --> AuthStoreMod
    Keys --> Router
    Convo --> Router
    Convo --> Orchestrator
    Orchestrator --> Registry
    Duplex --> Grounder
    Duplex --> NodeMgr
    Registry --> Safety
    Safety --> Registry
    Registry --> NodeMgr
    NodeMgr <--> PnpWS

    Router --> LLMs
    Duplex -. "Optional" .-> OptionalGPU
    Grounder -. "Optional" .-> OptionalGPU
    Registry --> WA
    WA --> WAProf
    Registry --> Blender
    Registry --> ADB
```

### Individual Component Architecture

#### 1. AI Routing, Circuit Breaker & Tool Safety Pipeline

```mermaid
flowchart LR
    Input["User Turn + System Prompt + Folded Context"] --> Router["ModelRouter"]
    Router --> Health["ProviderHealthTracker (EWMA + Cooldown)"]
    Health --> Primary["Primary Provider (e.g. Gemini)"]
    Primary -- "429 / 5xx / Timeout" --> Fallback["Fallback Chain (Groq / Gemini Flash / NVIDIA / Apex Mind / agy)"]
    Primary --> Parse["Tool Call / RIL Parser"]
    Fallback --> Parse
    Parse --> Probe["SafetyProbe (Block / Confirm / Allow)"]
    Probe -- "Block (rm -rf /, curl|sh, fork bomb)" --> Blocked["Reject & Audit"]
    Probe -- "Confirm-Gated Tool or Pattern" --> Gate["Prompt User (/api/tasks/confirm)"]
    Probe -- "Allow" --> Exec["ToolRegistry.execute()"]
    Gate -- "Approved" --> Exec
    Exec --> Target{"Desktop Action & Paired Laptop?"}
    Target -- "Yes" --> NodeRPC["NodeBridgeManager -> /ws/node (pnp/1)"]
    Target -- "No" --> LocalExec["Server / External API Tool"]
    NodeRPC --> Audit["Secret Redaction + SQLite audit_log"]
    LocalExec --> Audit
```

#### 2. `pnp/1` E2EE Node Bridge & Rust Desktop Companion

```mermaid
flowchart TD
    subgraph RustCompanion["desktop-rust Workspace (Linux & Windows)"]
        UI["paradox-ui (eframe/egui, Orb/Chat Bar, Cursor Overlay)"]
        Node["paradox-node (CLI, AuthClient, NodeClient, Reconnect)"]
        Proto["paradox-proto (13-byte Header, MSG_JSON/DELTA/AUDIO, RIL)"]
        Crypto["paradox-crypto (Ed25519, X25519, HKDF, ChaCha20-Poly1305, Argon2id Vault)"]
        Plat["paradox-platform (WindowsPlatform / LinuxPlatform / TileDeltaTracker / VAD Audio)"]
    end

    subgraph CloudServer["PARADOX Server"]
        AuthAPI["/api/auth/* & /api/devices/*"]
        NodeWS["/ws/node (ServerHandshake + NonceReplayCache)"]
        Bridge["NodeBridgeManager (SessionCipher + RPC Dispatch)"]
    end

    UI --> Node
    Node --> Proto
    Node --> Crypto
    Node --> Plat
    Node -- "HTTPS / Loopback + p1.* Token" --> AuthAPI
    Node <-->|"WSS / Binary Encrypted pnp/1 Frames"| NodeWS
    NodeWS <--> Bridge
```

#### 3. Multi-Agent DAG Orchestrator v2

```mermaid
flowchart LR
    Goal["OrchestratorRunRequest (Workers + Dependencies)"] --> Topo["Kahn Topological Wave Sort + Cycle Check"]
    Topo --> W1["Wave 1 (Bounded Semaphore)"]
    W1 --> BB[("Blackboard Artifact Store")]
    BB --> W2["Wave 2 (Context-Isolated Workers)"]
    W2 --> WT["Git Worktree Patch Capture (workspace='branch')"]
    W2 --> Guard["Stall & Budget Guards + Cooperative Steering"]
    Guard --> Mode{"direct_forward?"}
    Mode -- "Yes" --> Verbatim["forward_message (Verbatim Output)"]
    Mode -- "No" --> Verify["Optional Adversarial Verifier"]
    Verify --> Synth["Final Synthesis + WS orchestrator_event"]
    Verbatim --> Synth
```

#### 4. Full-Duplex Perception & Hybrid Grounding Ladder

```mermaid
flowchart LR
    Screen["Live Screen Frame (JPEG/PNG)"] --> Delta["FrameDeltaStream (dHash + 16x16 Tile Diff)"]
    Delta -- "Unchanged" --> Skip["Skip Upload (Update Skip Telemetry)"]
    Delta -- "Changed ROI" --> Spine["ObservationSpine (Folded Digest History)"]
    Spine --> T0["Tier 0: AT-SPI2 Semantic Lookup (0 Tokens)"]
    T0 -- "Miss" --> T1["Tier 1: Local Tesseract OCR (0 Tokens)"]
    T1 -- "Miss" --> T2["Tier 2: Optional SpecialistGrounder (UI-TARS-7B)"]
    T2 -- "Miss / Unset" --> T3["Tier 3: 2-Pass Zoom VLM Grounding (0..1000 Crop)"]
    T3 --> Verify["ROI Pixel-Diff Click Verification"]
```

### Data Flow and Sequence Diagrams

#### 1. Chat & Tool Execution Workflow

```mermaid
sequenceDiagram
    actor User
    participant Client as Web HUD / paradox-ui
    participant API as FastAPI (/api/chat/stream)
    participant Convo as ConversationManager
    participant LLM as ModelRouter
    participant Probe as SafetyProbe
    participant Tools as ToolRegistry
    participant DB as SQLite (memory.db)

    User->>Client: Enter prompt or voice utterance
    Client->>API: POST /api/chat/stream
    API->>Convo: process_turn(prompt)
    Convo->>DB: Load recent history & FTS5 memories
    Convo->>LLM: stream_generate(messages + folded context)
    LLM-->>Convo: Text delta or tool/RIL action plan
    opt Tool call requested
        Convo->>Probe: evaluate(tool_name, args)
        Probe-->>Convo: allow / confirm / block
        Convo->>Tools: execute(tool_name, args)
        Tools-->>Convo: ToolResult(ok, summary, data)
        Convo->>DB: Insert redacted audit_log entry
        Convo->>LLM: Follow-up synthesis with observation
    end
    Convo->>DB: Save conversation_history
    API-->>Client: SSE stream + events + artifact refs
```

#### 2. Encrypted `pnp/1` Handshake, Remote Action & Voice Audio Loop

```mermaid
sequenceDiagram
    participant Node as paradox-node / paradox-ui
    participant WS as /ws/node (ServerHandshake)
    participant Bridge as NodeBridgeManager
    participant STT as Gemini Audio STT / faster-whisper
    participant Brain as ConversationManager
    participant TTS as TTS Engine

    Node->>WS: JSON ClientHello (device_id, client_x25519_pub, nonce, ts, Ed25519 sig)
    WS->>WS: Verify device not revoked, clock skew <= 60s, Ed25519 sig, replay cache
    WS->>Node: JSON ServerHello (server_x25519_pub, nonce, session_id, Ed25519 sig)
    Note over Node,WS: Both derive c2s_key & s2c_key via HKDF-SHA256; plaintext frames rejected afterward
    Bridge->>Node: Encrypted MSG_JSON (window_visibility / overlay_cursor / RPC request)
    Node-->>Bridge: Encrypted MSG_JSON (RPC response / heartbeat)
    Node->>Bridge: Encrypted MSG_DELTA (u32 meta_len || JSON meta || ROI JPEG bytes)
    Node->>Bridge: Encrypted MSG_AUDIO (WAV PCM utterance from VAD mic)
    Bridge->>STT: Transcribe (Gemini native audio -> faster-whisper fallback)
    STT-->>Bridge: Transcript
    Bridge->>Brain: process_turn(transcript)
    Brain-->>Bridge: Reply text
    Bridge->>TTS: Synthesize reply audio
    Bridge->>Node: Encrypted MSG_JSON (chat_reply) + Encrypted MSG_AUDIO
```

#### 3. Background WhatsApp Monitor Workflow

```mermaid
sequenceDiagram
    participant Ticker as _reminder_ticker (10s loop)
    participant DB as SQLite (memories / preferences)
    participant WA as WhatsAppBridge (Playwright)
    participant Hub as WebSocket Hub (/ws)
    participant OS as Linux notify-send

    loop Every 10 seconds
        Ticker->>DB: list_memories(category="preferences")
        alt wa_monitor_enabled == "true" and interval elapsed
            Ticker->>WA: get_status(connect_if_needed=False)
            WA-->>Ticker: connected: true
            Ticker->>WA: read_chat(contact="", limit=8)
            WA-->>Ticker: Recent chat previews
            opt New message preview detected
                Ticker->>Hub: broadcast("system_alert", kind="whatsapp")
                Ticker->>OS: notify-send "PARADOX WhatsApp: <contact>"
            end
        end
    end
```

---

## Technology Stack

Verified from [`requirements.txt`](requirements.txt), [`pyproject.toml`](pyproject.toml), [`desktop-rust/Cargo.toml`](desktop-rust/Cargo.toml), [`Dockerfile`](Dockerfile), and source imports:

| Category | Technology | Actual Purpose in Project |
| :--- | :--- | :--- |
| **Python Backend** | `FastAPI`, `uvicorn[standard]`, `Pydantic`, `python-multipart` | Async REST API (`113` HTTP routes), SSE streaming, `3` WebSocket endpoints, uploads |
| **HTTP Clients** | `httpx`, `requests` | Async/sync calls to LLMs, FlashCUA, SpecialistGrounder, PolyHaven, Tripo3D, Meshy, HF |
| **Database** | `sqlite3` (WAL mode) + `FTS5` | Shared `memory.db` (`9` memory/ops tables + `memories_fts` + `5` auth/device tables) |
| **Auth & Crypto (Python)** | `argon2-cffi`, `cryptography`, `pyotp`, `hmac` | Argon2id password hashing, Ed25519/X25519/HKDF/ChaCha20-Poly1305 (`pnp/1`), TOTP 2FA |
| **AI / LLM Backends** | Gemini REST/SSE, NVIDIA NIM, Groq, Apex Mind (OpenAI-compat), Antigravity `agy` CLI | Multi-provider chat, tool/RIL calling, native audio STT, vision & video analysis |
| **Voice I/O** | `faster-whisper`, `edge-tts`, `PyAV`, `PipeWire`, optional `Cartesia` / `Piper` | Offline STT (`int8` CPU), TTS, acoustic echo cancellation, wake-word handling |
| **Browser & Messaging** | `playwright`, `beautifulsoup4`, `ddgs`, optional `Tavily` | Persistent WhatsApp Web bridge, CDP/interactive browser, web search |
| **Vision & Desktop (Linux)** | `mss`, `opencv-python-headless`, `pillow`, `pytesseract`, `psutil`, `AT-SPI2`, `MPRIS` | Screen/camera capture, OCR, telemetry, window/UI tree control, media control |
| **Docs & Media** | `pypdf`, `python-docx`, `reportlab`, `python-pptx`, `youtube-transcript-api`, `icalendar` | PDF/DOCX/PPTX creation, chart rendering (Pillow fallback), YouTube study, `.ics` calendar |
| **3D Studio** | `Blender` (`/snap/bin/blender`), PolyHaven CC0 API, Tripo3D / Meshy / HF ZeroGPU | Cycles rendering, `.gltf` asset import, Text-to-3D `.glb` generation, live add-on |
| **Rust Companion** | Rust `1.78+` (`2021` edition), `tokio`, `tokio-tungstenite` (`rustls`), `reqwest`, `clap`, `eframe`/`egui` `0.31` | Cross-platform `paradox-node` daemon and `paradox-ui` desktop companion |
| **Rust Crypto & OS** | `ed25519-dalek`, `x25519-dalek`, `chacha20poly1305`, `hkdf`, `sha2`, `argon2`, `zeroize`, `x11rb`, `windows-sys` | Byte-for-byte compatible `pnp/1`, encrypted vault, X11/XTest/RandR & Win32 GDI/Audio/Input/Overlay |
| **Tooling, CI & Packaging** | `cli-anything-hub`, `pytest`, Docker multi-stage build, GitHub Actions | Dynamic CLI discovery, `45` Python test modules, non-root container, Linux/Windows Rust builds |

---

## Project Directory Structure

```text
paradox/
├── .env.example                 # Template for API keys, defaults, Email, FlashCUA & Grounding
├── .github/workflows/
│   └── build-desktop-rust.yml   # CI: live Python/Rust bridge tests + Linux & Windows release builds
├── .gitignore                   # Excludes .venv, .env, *.db, caches, logs
├── CLOUD_DEPLOY.md              # Docker Compose / Caddy / PaaS deployment guide
├── Dockerfile                   # Multi-stage Python 3.12-slim non-root (UID 1000) image
├── PENDING_FEATURES.md          # Optional host-only integrations & v2 readiness checklist
├── README.md                    # Primary documentation (this file)
├── docker-compose.yml           # Localhost-bound service, 2g mem / 2.0 CPU, paradox_data volume
├── launch_paradox.sh            # Portable launcher (starts uvicorn + opens browser HUD)
├── pyproject.toml               # Package metadata (paradox-linux 0.1.0) & pytest config
├── requirements.txt             # Python dependencies
├── desktop-rust/                # Cross-platform Rust companion workspace
│   ├── Cargo.toml               # Workspace members, versions, release profile (LTO/strip)
│   ├── test_vectors/
│   │   └── pnp1_vectors.json    # Deterministic Python <-> Rust pnp/1 interop test vectors
│   └── crates/
│       ├── paradox-proto/       # Wire headers, MSG_JSON/DELTA/AUDIO framing, RIL parser
│       ├── paradox-crypto/      # Ed25519/X25519/HKDF/ChaCha20-Poly1305 & Argon2id vault
│       ├── paradox-platform/    # Linux (X11), Windows (Win32 DPI v2), Mock, TileDelta, VAD audio
│       ├── paradox-node/        # CLI (self-test/pair/connect), AuthClient, NodeClient, url_guard
│       └── paradox-ui/          # eframe/egui GUI, Orb/floating chat bar, WDA_EXCLUDEFROMCAPTURE overlay
├── docs/
│   ├── API_AND_SECURITY.md
│   ├── DEVELOPMENT_EVOLUTION.md
│   ├── FLASHCUA_WORKER_DEPLOY.md
│   ├── SKYDIVE_FLASHCUA_RESEARCH_AND_BLUEPRINT.md
│   ├── SYSTEM_DESIGN_V2.md
│   └── superpowers/             # Design specs & implementation plans
├── evals/
│   ├── dataset.py               # 52 stratified eval cases
│   ├── e2ee_bridge_eval.py      # 12-check E2EE bridge evaluation
│   ├── model_api_eval.py        # Multi-provider RIL/latency/fallback eval
│   ├── osworld_tasks.py         # Local OSWorld + ScreenSpot subset eval
│   ├── profiler.py              # Runtime profiler snapshot
│   ├── run_evals.py             # Main benchmark runner
│   └── latest_*.json            # Latest recorded evaluation reports
├── paradox/
│   ├── ai/                      # ModelRouter, circuit breaker, 5 providers, FlashCUA adapter, personality
│   ├── apps/                    # AT-SPI2 worker/bridge, MPRIS media, CLI-Anything bridge
│   ├── blender/                 # bpy studio wrapper, PolyHaven/AI 3D (.glb), live Blender add-on
│   ├── desktop/                 # Linux floating orb (QML), tray applet, Circle-to-Search overlay
│   ├── knowledge/               # Domain playbooks
│   ├── mcp/                     # MCP JSON-RPC 2.0 client (stdio & HTTP)
│   ├── memory/                  # SQLite WAL + FTS5 store, ContextFolder/ObservationSpine, context mgr
│   ├── orchestrator/            # MultiAgentOrchestrator (DAG waves, blackboard, steering, verifier)
│   ├── planner/                 # Task planner, replanner & RIL streaming parser
│   ├── research/                # Playwright/CDP browser, URL safety, PDF/PPTX/chart/web builders, visual QA
│   ├── runtime/                 # DuplexRuntime (perception/action loop + barge-in)
│   ├── server/
│   │   ├── app.py               # FastAPI wiring, auth middleware, tickers, 73 core routes + /ws
│   │   ├── auth.py              # AuthStore (Argon2id, TOTP, Ed25519 tokens, LoginRateLimiter)
│   │   ├── node_bridge.py       # NodeBridgeManager (pnp/1 sessions, Windows/Linux launch, RPC/audio)
│   │   ├── node_crypto.py       # Python pnp/1 implementation & test vector generator
│   │   ├── routers/             # auth, duplex, evals, flashcua, node, orchestrator, vision_stream
│   │   └── static/              # Web HUD (index.html, app.js, styles.css, aim_trainer.html)
│   ├── skills/                  # 15 built-in Markdown skills + loader
│   ├── system/                  # Telemetry, reminders, routines
│   ├── tools/                   # 24 tool modules (+ base.py) registering 181 tools + safety_probe.py
│   ├── vision/                  # Screen, camera, Circle-to-Search, frame_delta, HybridGrounder, specialist
│   ├── voice/                   # faster-whisper STT, edge-tts/Cartesia/Piper TTS, wake, AEC, manager
│   ├── whatsapp/                # Persistent Playwright WhatsApp Web bridge
│   ├── config.py                # DATA_DIR, MODEL_CATALOG, Settings, allowlisted .env updater
│   └── plugins.py               # Dynamic plugin loader
├── scripts/
│   ├── distill_apex_mind.py     # Apex Mind distillation script
│   └── train_apex_mind_colab.ipynb
└── tests/                       # 45 pytest modules (188 collected tests)
```

---

## Core Modules

### Backend (`paradox/`)
- [`paradox/config.py`](paradox/config.py): Resolves `DATA_DIR` (`PARADOX_DATA_DIR` or `~/.paradox`), loads project `.env` then `~/.paradox/.env` (private keys override), defines `MODEL_CATALOG`, `ParadoxSettings`, `VoiceSettings`, and `ALLOWED_ENV_KEYS` / `SECRET_ENV_KEYS`.
- [`paradox/server/app.py`](paradox/server/app.py): Wires `MemoryStore`, `AuthStore`, `ModelRouter`, `NodeBridgeManager`, `MultiAgentOrchestrator`, `DuplexRuntime`, `HybridGrounder`, `FlashCUAWorker`, `SpecialistGrounder`, `WhatsAppBridge`, `ToolRegistry`, auth middleware, and background tickers (`_telemetry_ticker`, `_reminder_ticker`).
- [`paradox/server/auth.py`](paradox/server/auth.py): Single-owner authentication (`MIN_PASSWORD_LEN = 12`), Argon2id hashing, ChaCha20-Poly1305 encrypted TOTP secrets (`totp_last_used_step` replay guard), Ed25519 `p1.*` access tokens (`900s` TTL), rotating refresh tokens (`7d` TTL, reuse revokes session), and `LoginRateLimiter`.
- [`paradox/server/node_crypto.py`](paradox/server/node_crypto.py) & [`paradox/server/node_bridge.py`](paradox/server/node_bridge.py): Server-side `pnp/1` protocol (13-byte header, strict monotonic nonces, `MAX_CLOCK_SKEW_MS = 60_000`, `MAX_META_LEN = 64 KiB`, `MAX_AUDIO_BYTES = 10 MiB`), live-stream screenshot caching, OS-aware app launching (`ShellExecuteW`/PowerShell `Start-Process` + `focus_window` polling + fuzzy `list_apps`), and `overlay_cursor` / `window_visibility` / `MSG_AUDIO` messaging.
- [`paradox/ai/router.py`](paradox/ai/router.py) & [`paradox/ai/antigravity_provider.py`](paradox/ai/antigravity_provider.py): Hot-swappable 5-provider routing with EWMA latency & circuit breaker; `AntigravityProvider` invokes `agy -p --output-format json|stream-json --disable-slash-commands --sandbox`.
- [`paradox/tools/__init__.py`](paradox/tools/__init__.py) & [`paradox/tools/safety_probe.py`](paradox/tools/safety_probe.py): Registers 181 tools across 23 categories (`agent`: 5, `app`: 6, `apps`: 14, `audio`: 1, `blender`: 7, `calendar`: 2, `camera`: 2, `communication`: 12, `developer`: 17, `document`: 12, `file`: 9, `input`: 7, `mcp`: 6, `memory`: 2, `node`: 11, `phone`: 9, `reminder`: 4, `routine`: 6, `self_config`: 4, `system`: 17, `vision`: 7, `web`: 16, `workflow`: 5).
- [`paradox/orchestrator/engine.py`](paradox/orchestrator/engine.py): Multi-agent DAG engine with Kahn wave sorting, cycle rejection, blackboard, `forward_message`, stall detection, cooperative steering, git worktree diff/patch capture, and adversarial verifier.
- [`paradox/vision/grounding.py`](paradox/vision/grounding.py) & [`paradox/tools/vision_tools.py`](paradox/tools/vision_tools.py): 3-tier `AT-SPI2` → OCR → VLM grounder plus 2-pass zoomed crop refinement (normalized `0..1000` coordinates) and ROI pixel-diff verification.

### Rust Desktop Companion (`desktop-rust/crates/`)
- `paradox-proto`: Binary frame header, `FrameDeltaMeta`, `MSG_JSON` (`0x01`), `MSG_DELTA` (`0x02`), `MSG_AUDIO` (`0x03`), RPC payloads, and PARADOX-RIL parser.
- `paradox-crypto`: Device identity (`Ed25519`), `pnp/1` handshake and directional `ChaCha20-Poly1305` cipher, and `EncryptedVault` (`Argon2id` + `ChaCha20-Poly1305` with atomic `0600` temp-file rename).
- `paradox-platform`: Unified `PlatformBackend` trait implemented for `LinuxPlatform` (`x11rb` + `xtest` + `randr`), `WindowsPlatform` (`windows-sys`, DPI awareness v2, `Win32` input/GDI/Shell), and `MockPlatform`, plus `TileDeltaTracker`, `VadTracker`, `AudioRecorder`/`AudioPlayer`, and `fs_safe`.
- `paradox-node`: `paradox-node` CLI (`self-test`, `pair`, `connect`), TLS/loopback transport guard (`url_guard.rs`), `AuthClient`, reconnecting `NodeClient`, and deterministic self-diagnostics.
- `paradox-ui`: `eframe`/`egui` companion with `ORB_SIZE` (`580x108`) floating chat bar / `DECK_SIZE` (`980x680`) full workbench, always-on VAD mic polling, push-to-talk, auto-hide/restore during screen capture, and Win32 click-through cursor overlay with `SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)`.

---

## Database Architecture

Both `MemoryStore` ([`paradox/memory/store.py`](paradox/memory/store.py)) and `AuthStore` ([`paradox/server/auth.py`](paradox/server/auth.py)) share a single SQLite database (`~/.paradox/memory.db`, `PRAGMA journal_mode=WAL`, `chmod 600` enforced on POSIX for `.db`, `-wal`, `-shm` by `AuthStore`): **14 relational tables** plus the `memories_fts` (`FTS5`) virtual table synced via triggers (`memories_ai`, `memories_ad`, `memories_au`).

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
    owner_account {
        INTEGER id PK
        TEXT username UK
        TEXT password_hash
        TEXT totp_secret_enc
        INTEGER totp_enabled
        INTEGER totp_last_used_step
        INTEGER created_at
        INTEGER updated_at
    }
    auth_sessions {
        TEXT session_id PK
        TEXT username
        TEXT refresh_hash UK
        TEXT device_label
        TEXT client_ip
        INTEGER created_at
        INTEGER expires_at
        INTEGER revoked_at
    }
    auth_sessions_rotated {
        TEXT refresh_hash PK
        TEXT session_id FK
        INTEGER rotated_at
    }
    paired_devices {
        TEXT device_id PK
        TEXT device_name
        TEXT os
        TEXT arch
        TEXT ed25519_pub_b64 UK
        TEXT capabilities_json
        INTEGER created_at
        INTEGER last_seen_at
        INTEGER revoked_at
    }
    auth_audit_log {
        INTEGER id PK
        TEXT event
        TEXT actor
        TEXT detail
        TEXT client_ip
        INTEGER timestamp
    }

    auth_sessions ||--o{ auth_sessions_rotated : "rotates"
```

- `memories` enforces `UNIQUE(category, key)` and mirrors into `memories_fts` (`FTS5`).
- `owner_account` enforces single-owner semantics with `CHECK (id = 1)`.
- `auth_sessions_rotated` cascades deletes via `FOREIGN KEY (session_id) REFERENCES auth_sessions(session_id) ON DELETE CASCADE` and stores SHA-256 hashes of rotated refresh tokens to detect reuse.

---

## API Documentation

### Authentication Model ([`paradox/server/app.py`](paradox/server/app.py), [`paradox/server/routers/auth.py`](paradox/server/routers/auth.py))
- **Public paths**: `/api/health`, `/api/auth/server-key`, `/api/auth/login`, `/api/auth/refresh`, `/api/auth/bootstrap`, and `/static/*`.
- **Owner session (`p1.*`)**: Ed25519-signed access token (`Authorization: Bearer p1...` or `HttpOnly` `paradox_access` cookie; 15-min TTL) backed by an active unrevoked SQLite session.
- **API token (`PARADOX_API_TOKEN`)**: Verified with `hmac.compare_digest` via `Authorization: Bearer <token>`, `?token=<token>` (sets `paradox_token` cookie), or `paradox_token` cookie.
- **Strict auth paths**: `/api/auth/logout`, `/api/auth/audit`, `/api/auth/totp/*`, `/api/devices*`, and `/api/nodes*` disable silent localhost bypass once `owner_account` is bootstrapped or `PARADOX_API_TOKEN` is set.
- **Unbootstrapped default**: Loopback (`127.0.0.1`, `::1`, `localhost`) is allowed when neither an owner account nor `PARADOX_API_TOKEN` exists. Remote unauthenticated access is denied unless `PARADOX_ALLOW_REMOTE_UNAUTH=1`. Once bootstrapped, `PARADOX_AUTH_ALLOW_LOCALHOST` defaults to `0` (explicitly set `1` to re-enable loopback bypass on non-strict routes).

The server exposes **116 routes** (`113` HTTP + `3` WebSocket). Key endpoints grouped by subsystem:

#### Core, Chat, Voice & System (`paradox/server/app.py`)
| Method | Endpoint | Purpose | Auth |
| :--- | :--- | :--- | :--- |
| `GET` | `/` , `/aim-trainer` | Web HUD and pointer-latency Aim Trainer UI | Session / Token / Local |
| `GET` | `/api/health` | Status, phase, tool count, active primary/fallback models | Public |
| `GET` | `/api/telemetry` | Live CPU, RAM, disk, battery, network stats | Session / Token / Local |
| `GET` / `POST` | `/api/models`, `/api/models/select` | List catalog & hot-swap primary/fallback/vision models | Session / Token / Local |
| `GET` / `PUT` | `/api/settings` | Read or update runtime & voice settings | Session / Token / Local |
| `GET` / `POST` | `/api/config/integrations`, `/api/config/email`, `/api/config/email/verify` | Integration status and email setup/test | Session / Token / Local |
| `POST` | `/api/chat`, `/api/chat/stream`, `/api/chat/upload` | Non-streaming chat, SSE streaming chat, attachment upload | Session / Token / Local |
| `POST` / `GET` | `/api/voice/stt`, `/api/voice/tts`, `/api/voice/tts/offline`, `/api/voice/quick`, `/api/voice/stop`, `/api/voices` | Speech-to-text, TTS, voice listing & stop | Session / Token / Local |
| `GET` / `DELETE` | `/api/history` | Fetch or clear conversation history | Session / Token / Local |
| `GET` / `POST` / `PUT` / `DELETE` | `/api/memories`, `/api/memories/{memory_id}` | CRUD long-term `FTS5` memories | Session / Token / Local |
| `GET` | `/api/tools`, `/api/audit`, `/api/calendar`, `/api/weather`, `/api/shortcuts`, `/api/templates`, `/api/lan-qr`, `/api/system/lan-info` | Tool registry, audit log, calendar, shortcuts, LAN info/QR | Session / Token / Local |
| `GET` / `POST` / `DELETE` | `/api/reminders`, `/api/reminders/{reminder_id}`, `/api/routines`, `/api/routines/{name}`, `/api/macros`, `/api/macros/{name}/run`, `/api/macros/{name}` | Manage reminders, routines, and macros | Session / Token / Local |
| `GET` / `POST` | `/api/apps`, `/api/apps/windows`, `/api/apps/inspect`, `/api/cli-hub/status`, `/api/cli-hub/search`, `/api/media/control`, `/api/system/media`, `/api/window/tile`, `/api/hotkey/trigger`, `/api/dock/show`, `/api/dock/hide`, `/api/tray/launch` | Desktop app/window/CLI-Hub/media/applet control | Session / Token / Local |
| `GET` / `POST` | `/api/whatsapp/status`, `/api/whatsapp/connect`, `/api/whatsapp/disconnect`, `/api/whatsapp/contacts` | Playwright WhatsApp Web bridge control | Session / Token / Local |
| `GET` / `POST` | `/api/mcp/servers`, `/api/mcp/servers/{name}/refresh` | MCP server status and refresh | Session / Token / Local |
| `GET` / `POST` | `/api/vision/screen-frame`, `/api/vision/screen-share/stop`, `/api/vision/authorize-input`, `/api/vision/circle-overlay`, `/api/vision/circle-search`, `/api/vision/artifact/{kind}/{filename}`, `/api/docs/view` | Vision screen share, Circle-to-Search, artifact viewer | Session / Token / Local |
| `GET` / `POST` | `/api/backup/export`, `/api/backup/restore`, `/api/tasks/confirm` | Encrypted/JSON backup and confirmation gate approval | Session / Token / Local |
| `WS` | `/ws` | Real-time HUD telemetry, alerts, state & TTS events | Session / Token / Local |

#### Auth, Devices & `pnp/1` Nodes (`routers/auth.py`, `routers/node.py`)
| Method | Endpoint | Purpose | Auth |
| :--- | :--- | :--- | :--- |
| `GET` | `/api/auth/server-key` | Server Ed25519 pubkey, fingerprint, bootstrap & TOTP flags | Public |
| `POST` | `/api/auth/bootstrap` | Create single owner account (once, min 12-char password) | Loopback or `PARADOX_API_TOKEN` |
| `POST` | `/api/auth/login`, `/api/auth/refresh` | Login (password + optional TOTP) and rotate refresh token | Public (rate-limited) |
| `POST` | `/api/auth/logout` | Revoke active session & clear cookie | Strict (`p1.*` / API token) |
| `POST` | `/api/auth/totp/setup`, `/api/auth/totp/enable`, `/api/auth/totp/disable` | Manage TOTP 2FA (rate-limited enable/disable) | Strict (`p1.*` / API token) |
| `GET` / `POST` | `/api/devices`, `/api/devices/pair`, `/api/devices/{device_id}/revoke` | Pair, list, and revoke Ed25519 devices (disconnects live WS) | Strict (`p1.*` / API token) |
| `GET` | `/api/auth/audit` | Read authentication & pairing audit log | Strict (`p1.*` / API token) |
| `GET` / `POST` | `/api/nodes`, `/api/nodes/target`, `/api/nodes/{device_id}/barge-in` | List live nodes, switch `cloud`/device target, trigger barge-in | Strict (`p1.*` / API token) |
| `WS` | `/ws/node` | Mutual Ed25519 + X25519 + ChaCha20-Poly1305 (`pnp/1`) bridge | Ed25519 device handshake |

#### Orchestrator, Duplex, Vision Stream, FlashCUA & Evals (`routers/*.py`)
| Method | Endpoint | Purpose | Auth |
| :--- | :--- | :--- | :--- |
| `GET` / `POST` | `/api/orchestrator/runs`, `/api/orchestrator/runs/{run_id}`, `/api/orchestrator/run`, `/api/orchestrator/runs/{run_id}/steer`, `/api/orchestrator/runs/{run_id}/cancel` | Run, inspect, steer, and cancel multi-agent DAG workflows | Session / Token / Local |
| `GET` / `POST` | `/api/duplex/status`, `/api/duplex/start`, `/api/duplex/stop`, `/api/duplex/barge-in`, `/api/duplex/spine/recall`, `/api/duplex/ground` | Control full-duplex perception/action loop & grounding probe | Session / Token / Local |
| `WS` | `/ws/stream` | Binary frame-delta & JSON barge-in WebSocket | Session / Token / Local |
| `GET` / `POST` | `/api/vision/stream-stats`, `/api/vision/stream-reset`, `/api/vision/frame-delta` | `FrameDeltaStream` ingestion and bandwidth telemetry | Session / Token / Local |
| `GET` / `POST` | `/api/flashcua/status`, `/api/flashcua/probe`, `/api/flashcua/step` | Remote FlashCUA GPU worker & SpecialistGrounder status/step | Session / Token / Local |
| `GET` / `POST` | `/api/providers/health`, `/api/system/readiness`, `/api/evals/latest`, `/api/evals/run`, `/api/evals/profiler`, `/api/evals/osworld`, `/api/evals/osworld/latest`, `/api/evals/aim-trainer` | Circuit-breaker health, readiness probe, and eval runners | Session / Token / Local |

---

## Installation and Setup

### Prerequisites
- **Python backend**: Python `>=3.11` (Docker uses `python:3.12-slim`).
- **Optional host tools**: `ffmpeg`, `tesseract-ocr`, `git`, `libnotify-bin` (`notify-send`), `blender` (`/snap/bin/blender`), Playwright Chromium, and `android-tools-adb` (for `PHONE_*` tools).
- **Rust desktop companion** (optional, required to build `paradox-node` / `paradox-ui` locally): Rust `>=1.78` (`rustup` / `cargo`). On Linux, `paradox-ui` / `eframe` requires standard display/GL runtime libraries; CI builds both `x86_64-unknown-linux-gnu` and `x86_64-pc-windows-msvc` release artifacts.

### 1. Clone & Install Python Backend

```bash
git clone https://github.com/llogith2008/paradox.git
cd paradox
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 2. Configure OS-Local Secrets

Never commit `.env`, databases, or key files. Store secrets outside the repository with owner-only permissions:

```bash
mkdir -p ~/.paradox
chmod 700 ~/.paradox
cp .env.example ~/.paradox/.env
chmod 600 ~/.paradox/.env
```

Edit `~/.paradox/.env` to add `GEMINI_API_KEY` (and any optional keys below).

### 3. Build the Rust Desktop Companion (Optional)

```bash
cd desktop-rust
cargo build --workspace --release
```

Prebuilt release binaries (`paradox-node`, `paradox-ui`, and `.exe` equivalents) are also built as artifacts by [`.github/workflows/build-desktop-rust.yml`](.github/workflows/build-desktop-rust.yml).

---

## Environment Variables

Verified from `paradox/config.py`, `paradox/`, `desktop-rust/`, and `.env.example`:

### Python Backend Variables
| Variable | Purpose | Required |
| :--- | :--- | :--- |
| `GEMINI_API_KEY` | Primary Gemini LLM, streaming, native audio STT, vision/video audit | **Yes** (or another LLM key / `agy`) |
| `NVIDIA_API_KEY` | NVIDIA NIM fallback LLM & vision models | No |
| `GROQ_API_KEY` | Groq LLM inference provider | No |
| `APEX_MIND_BASE_URL`, `APEX_MIND_API_KEY`, `APEX_MIND_MODEL` | Custom OpenAI-compatible endpoint | No |
| `AGY_BIN`, `AGY_HOME` | Override path/home for official `agy` CLI provider | No |
| `HF_TOKEN` | HuggingFace inference / ZeroGPU auth (`FLUX`, `Hunyuan3D-2`) | No |
| `TRIPO_API_KEY` | Dedicated Tripo3D Text-to-3D `.glb` API | No |
| `MESHY_API_KEY` | Dedicated Meshy v2 Text-to-3D `.glb` API | No |
| `TAVILY_API_KEY` | Optional Tavily web/image search provider | No |
| `CARTESIA_API_KEY` | Optional Cartesia low-latency TTS | No |
| `EMAIL_ADDRESS`, `EMAIL_APP_PASSWORD`, `EMAIL_IMAP_HOST`, `EMAIL_SMTP_HOST` | IMAP/SMTP email integration | No |
| `CALENDAR_ICS_URL` | Optional read-only remote Google Calendar ICS feed | No |
| `FLASHCUA_BASE_URL`, `FLASHCUA_API_KEY`, `FLASHCUA_MODEL`, `FLASHCUA_TIMEOUT_SEC`, `FLASHCUA_JPEG_QUALITY` | Optional remote FlashCUA GPU worker client | No |
| `GROUNDING_BASE_URL`, `GROUNDING_API_KEY`, `GROUNDING_MODEL` | Optional GUI grounding specialist (e.g., `ui-tars-7b`) | No |
| `PARADOX_DEFAULT_PROVIDER`, `PARADOX_DEFAULT_MODEL` | Primary provider/model defaults | No |
| `PARADOX_FALLBACK_PROVIDER`, `PARADOX_FALLBACK_MODEL` | Fallback provider/model defaults | No |
| `PARADOX_VISION_PROVIDER`, `PARADOX_VISION_MODEL`, `PARADOX_GEMINI_VISION_MODEL`, `PARADOX_GEMINI_VIDEO_MODEL` | Vision and video model overrides | No |
| `PARADOX_WHISPER_MODEL`, `PARADOX_PIPER_MODEL` | Offline Whisper model size (`base` default) & Piper TTS model path | No |
| `PARADOX_API_TOKEN` | Static Bearer/cookie API token for non-localhost/admin access | No |
| `PARADOX_AUTH_ALLOW_LOCALHOST` | Allow loopback bypass on non-strict routes (`1` unbootstrapped / `0` once bootstrapped) | No |
| `PARADOX_ALLOW_REMOTE_UNAUTH` | Set `1` only for isolated testing to allow unauthenticated remote access when unbootstrapped | No |
| `PARADOX_DATA_DIR`, `PARADOX_PORT`, `PARADOX_CDP_PORT`, `PARADOX_URL` | Data dir (`~/.paradox`), HTTP port (`8765`), CDP port (`9222`), and self URL | No |

> **Note on `CLOUD_DEPLOY.md`**: [`CLOUD_DEPLOY.md`](CLOUD_DEPLOY.md) references `PARADOX_AUTH_TOKEN`, whereas the actual runtime code in [`paradox/config.py`](paradox/config.py) and [`paradox/server/app.py`](paradox/server/app.py) reads **`PARADOX_API_TOKEN`**. Use `PARADOX_API_TOKEN`.

### Rust Companion / Test Variables
| Variable | Purpose | Required |
| :--- | :--- | :--- |
| `PARADOX_PASSWORD` | Owner password for non-interactive `paradox-node pair` | No (prompts if unset) |
| `PARADOX_VAULT_PASSPHRASE` | Vault passphrase for `paradox-node pair` / `connect` | No (prompts if unset) |
| `PARADOX_TOTP_CODE` | TOTP 2FA code for `paradox-node pair` | No (prompts if TOTP enabled) |
| `PARADOX_TRUST_FINGERPRINT` | Pin expected server Ed25519 fingerprint during `pair` | No (prompts if unset) |
| `PARADOX_REPO`, `PARADOX_PYTHON` | Used by `live_python_bridge` integration test in `paradox-node` | Tests only |

---

## Running the Application

### Option 1: Portable Launcher (Backend + Browser HUD)
```bash
./launch_paradox.sh
```
Starts `uvicorn paradox.server.app:app --host 127.0.0.1 --port "${PARADOX_PORT:-8765}"` (or reuses an already-running instance) and opens the browser HUD.

### Option 2: Direct FastAPI Server
```bash
.venv/bin/uvicorn paradox.server.app:app --host 127.0.0.1 --port 8765
```
Open `http://127.0.0.1:8765` (or `http://127.0.0.1:8765/aim-trainer`).

### Option 3: Rust Desktop Companion (`paradox-ui` & `paradox-node`)
```bash
# Offline deterministic diagnostics
./desktop-rust/target/release/paradox-node self-test
./desktop-rust/target/release/paradox-ui --self-test

# Pair laptop (bootstraps owner if --bootstrap is passed on first run)
./desktop-rust/target/release/paradox-node pair \
  --url http://127.0.0.1:8765 \
  --username owner \
  --device-name my-laptop \
  --bootstrap

# Headless encrypted daemon with optional live frame-delta streaming
./desktop-rust/target/release/paradox-node connect --stream --fps 2.0

# Native GUI companion (Orb / floating chat bar + Deck + overlay)
./desktop-rust/target/release/paradox-ui
```
Note: `paradox-ui` defaults the server URL field to `http://127.0.0.1:8787` (`desktop-rust/crates/paradox-ui/src/app.rs`); update it to match your server port (e.g., `8765` or your HTTPS cloud URL). Non-loopback URLs require `https://` / `wss://` (`url_guard.rs`).

---

## Docker Configuration

Verified from [`Dockerfile`](Dockerfile) and [`docker-compose.yml`](docker-compose.yml):

- **Multi-stage `Dockerfile`**: Uses `python:3.12-slim` builder (installs `requirements.txt` excluding `pytest`) and runtime stage with `ffmpeg`, `ca-certificates`, `curl`, `git`, `tesseract-ocr`.
- **Non-root user**: Runs as `paradox` (UID/GID `1000`) with `PARADOX_DATA_DIR=/home/paradox/.paradox`.
- **Healthcheck**: Polls `http://127.0.0.1:${PORT:-8765}/api/health` every `30s` (`start_period=25s`, `retries=3`).
- **`docker-compose.yml`**: Binds `${PARADOX_BIND:-127.0.0.1}:${PORT:-8765}:8765`, loads `.env`, mounts named volume `paradox_data:/home/paradox/.paradox`, caps resources (`mem_limit: 2g`, `cpus: "2.0"`), and rotates JSON logs (`10m` × `3`).

```bash
docker compose up -d --build
```

> Headless containers do not provide a host Linux desktop session (`AT-SPI2`, PipeWire AEC, local Blender GUI, or Playwright GUI window). Pair a laptop via `paradox-node` / `paradox-ui` for desktop control.

---

## Deployment

### Verified Repository Configurations
1. **Docker Compose (VPS / Home Server)**: Configure `.env` with `GEMINI_API_KEY`, optional provider keys, and `PARADOX_API_TOKEN`, then run `docker compose up -d --build`. For public HTTPS (required by browsers for `getUserMedia` mic access and by `paradox-node` for non-loopback `wss://`), terminate TLS in front with Caddy or a Cloudflare Tunnel (see [`CLOUD_DEPLOY.md`](CLOUD_DEPLOY.md)).
2. **GitHub Actions Desktop Builds**: [`.github/workflows/build-desktop-rust.yml`](.github/workflows/build-desktop-rust.yml) runs `cargo test --workspace --locked` (including the live Python ↔ Rust E2EE bridge test) and builds release binaries on `ubuntu-latest` (`x86_64-unknown-linux-gnu`) and `windows-latest` (`x86_64-pc-windows-msvc`), uploading artifacts `paradox-desktop-linux-x86_64` and `paradox-desktop-windows-x86_64`.
3. **Optional FlashCUA GPU Worker**: Reference guide in [`docs/FLASHCUA_WORKER_DEPLOY.md`](docs/FLASHCUA_WORKER_DEPLOY.md).

No live production deployment URL is verified inside this repository.

---

## Security and Reliability

### Existing Protections
- **OS-Local Secrets & Redaction**: `~/.paradox/.env` (`chmod 600`) and `auth_master.key` / `node_host_ed25519.key` (`0600` atomic writes). `MemoryStore._validate_memory_entry` rejects saving secrets/OTPs/API keys; `paradox/tools/__init__.py` redacts token patterns from audit log entries.
- **Single-Owner Auth & 2FA**: Argon2id password hashing (min 12 chars), ChaCha20-Poly1305-encrypted TOTP secrets with `totp_last_used_step` replay rejection, Ed25519 `p1.*` access tokens, rotating refresh tokens (reuse revokes the entire session), and sliding-window rate limits on `/api/auth/login` (`5/60s`), `/api/auth/refresh` (`10/60s`), and `/api/auth/totp/{enable,disable}` (`5/60s`).
- **End-to-End Encrypted `pnp/1` Transport**: Mutual Ed25519-authenticated X25519 handshake, rejects all-zero shared secrets (RFC 7748), HKDF-SHA256 directional keys, strict monotonic `ChaCha20-Poly1305` frame nonces, 60 s clock-skew limit, nonce replay cache, and rejection of plaintext text frames post-handshake. Revoking a device closes its live socket (`4401`).
- **Transport & Path Sandboxing**: `url_guard.rs` enforces HTTPS/WSS outside loopback; `node_tools.py` blocks sensitive remote segments (`.env`, `.ssh`, `.aws`, `.gnupg`, `.kube`, `.docker`, `.paradox`, `*.pem`, `*.key`, `id_*`, etc.); `file_tools.py` scopes files to `$HOME`; `validate_blender_script()` AST-blocks unsafe Python imports/calls.
- **Pre-Execution `SafetyProbe` & Confirmation Gates**: Hard-blocks catastrophic shell payloads (`rm -rf /`, fork bombs, `curl|sh`, `mkfs`/`dd of=/dev/`, writes to `/etc`/`/usr`/`/boot`/etc.) and marks **24 tools** as `requires_confirmation=True` (including `WHATSAPP_SEND`, `EMAIL_SEND`, `CODE_EXEC`, `NODE_RUN_COMMAND`, `NODE_FILE_WRITE`, `PHONE_CALL`, `PHONE_TAP`, `SELF_UPDATE_ENV`, `ROUTINE_DELETE`, `MEMORY_DELETE`).
- **Resilient Routing**: `ProviderHealthTracker` applies EWMA latency tracking and circuit-breaker cooldowns on `429`/`5xx`/timeouts.

### Gaps & Recommendations
- **General API rate limiting**: Rate limiting currently covers auth/refresh/TOTP routes (`LoginRateLimiter`), not general chat, tool, or upload endpoints. Add reverse-proxy or middleware throttling before exposing to the public internet.
- **In-memory rate limiter state**: `LoginRateLimiter` resets on process restart and does not coordinate across multiple workers.
- **Unbootstrapped loopback convenience**: Complete `/api/auth/bootstrap` + TOTP setup (or set `PARADOX_API_TOKEN`) on any shared or remote host.
- **ZeroGPU public quotas**: `BLENDER_GENERATE_3D` falls back to public HuggingFace ZeroGPU Spaces when `TRIPO_API_KEY` / `MESHY_API_KEY` are absent; those impose burst/daily limits.
- **Unverified TLS/deployment hardening**: HTTPS termination, firewall rules, and OS-level backups are outside repository automation and must be configured per host.

---

## Testing and Evaluation

### Automated Test Commands
```bash
# Python backend & security tests (45 modules, 188 collected tests)
.venv/bin/pytest -q --tb=short

# Rust workspace tests (crypto, pnp1_vectors.json, proto, live Python <-> Rust bridge)
cd desktop-rust && cargo test --workspace --locked

# Evaluation suites
.venv/bin/python -m evals.run_evals
.venv/bin/python -m evals.e2ee_bridge_eval
```

### Verification Status & Recorded Repository Reports
- **This documentation pass**: Verified `188` Python tests collected across `45` test modules via `.venv/bin/pytest --collect-only -q`; full `pytest` and `cargo test` suites were **not** re-executed during this documentation-only update.
- **Historical baseline ([`docs/DEVELOPMENT_EVOLUTION.md`](docs/DEVELOPMENT_EVOLUTION.md))**: Pre-v2/pre-Rust portable snapshot recorded `115 / 115` passing tests.
- **Committed eval artifacts in `evals/`** (values read directly from JSON reports in the repo):
  - [`evals/latest_report.json`](evals/latest_report.json): `52 / 52` passed (`overall_score: 1.0`, `frame_delta_skip_rate: 0.8`, `frame_delta_byte_savings_rate: 0.9204`, `context_savings_rate: 0.7675`, `dag_parallel_speedup: 2.97`).
  - [`evals/latest_e2ee_eval.json`](evals/latest_e2ee_eval.json) (`2026-12-30`): `12 / 12` passed (`all_passed: true`).
  - [`evals/latest_osworld.json`](evals/latest_osworld.json): `12 / 12` passed (`success_rate: 1.0`, `screenspot_subset: 4/4` OCR hits, `avg_latency_ms: 149.36`, `zero_token_rate: 1.0`).
  - [`evals/latest_model_api_eval.json`](evals/latest_model_api_eval.json) (`2026-12-29`): 3 providers tested (`gemini`, `nvidia`, `antigravity`); `ok_count: 2`, `degraded_count: 1`, `error_count: 0`, `fallback_test_passed: true`, `safety_baseline_passed: true`.

### Coverage Notes
Unit tests mock external LLM, Playwright, and network calls; live end-to-end reliability against external APIs (Gemini, NVIDIA, Groq, WhatsApp Web, HuggingFace ZeroGPU, Tripo3D/Meshy) depends on valid runtime credentials, quotas, and network availability.

---

## Limitations

- **WhatsApp calling on Linux**: Meta does not ship a native calling-enabled WhatsApp Desktop client for Linux, and WhatsApp Web does not support in-browser VoIP calls. Outbound calls require routing through Android via ADB (`PHONE_CALL`).
- **Default port mismatch in `paradox-ui`**: `paradox-ui` initializes its server URL input to `http://127.0.0.1:8787`, while the FastAPI server and Docker config default to `8765`.
- **`CLOUD_DEPLOY.md` env var name**: Lists `PARADOX_AUTH_TOKEN` instead of `PARADOX_API_TOKEN` (used by code).
- **Local GPU requirement for heavy models**: Machines without a dedicated GPU rely on cloud LLM APIs, optional remote FlashCUA GPU workers, or cloud Text-to-3D APIs.
- **Linux Wayland input differences**: `paradox-platform`'s Linux backend targets `x11rb` (`XTest`/`RandR`); pure Wayland sessions without XWayland/portal permissions may have restricted input or capture capabilities.
- **No root license file**: No top-level `LICENSE` file is currently present in the repository (`desktop-rust/Cargo.toml` specifies `license = "MIT"`).

---

## Future Enhancements

- Align `CLOUD_DEPLOY.md` (`PARADOX_API_TOKEN`) and `paradox-ui` default port (`8765` vs `8787`).
- Add general request rate limiting and distributed/persistent limiter backing for multi-worker cloud deployments.
- Add automated Playwright end-to-end browser CI checks alongside the existing Rust/Python CI workflow.
- Full native Wayland portal capture/input backend in `paradox-platform/src/linux.rs`.
- Optional Gemini Live bidirectional WebSocket audio streaming and remote Telegram bot interface.
- Add a top-level `LICENSE` file clarifying licensing for the Python backend alongside the Rust workspace's MIT declaration.

---

## Contribution Guidelines

1. Fork the repository and create a feature branch.
2. Keep all secrets in `~/.paradox/.env` — never commit `.env`, `*.db`, `*.key`, or `whatsapp_profile/`.
3. Preserve `pnp/1` cross-language compatibility: if changing wire framing or crypto, update both `paradox/server/node_crypto.py` and `desktop-rust/crates/paradox-{crypto,proto}` and regenerate/verify `desktop-rust/test_vectors/pnp1_vectors.json`.
4. Add unit tests under `tests/` (or Rust crate tests) and verify `.venv/bin/pytest -q --tb=short` and `cargo test --workspace --locked` before opening a pull request.

---

## License

No root-level `LICENSE` file is present in the repository for the Python backend (`paradox/`). The Rust workspace manifest ([`desktop-rust/Cargo.toml`](desktop-rust/Cargo.toml)) declares `license = "MIT"`.

---

## Acknowledgements and Additional Documentation

- **API Integrations & OS-Local Security**: [`docs/API_AND_SECURITY.md`](docs/API_AND_SECURITY.md)
- **System Design & v2 Architecture Audit**: [`docs/SYSTEM_DESIGN_V2.md`](docs/SYSTEM_DESIGN_V2.md)
- **Skydive / FlashCUA Research Blueprint**: [`docs/SKYDIVE_FLASHCUA_RESEARCH_AND_BLUEPRINT.md`](docs/SKYDIVE_FLASHCUA_RESEARCH_AND_BLUEPRINT.md)
- **FlashCUA Worker Deployment Guide**: [`docs/FLASHCUA_WORKER_DEPLOY.md`](docs/FLASHCUA_WORKER_DEPLOY.md)
- **Development Evolution & Baseline Report**: [`docs/DEVELOPMENT_EVOLUTION.md`](docs/DEVELOPMENT_EVOLUTION.md)
- **Cloud Deployment Guide**: [`CLOUD_DEPLOY.md`](CLOUD_DEPLOY.md)
- **Optional Host-Only Features Checklist**: [`PENDING_FEATURES.md`](PENDING_FEATURES.md)
- **Rust Desktop E2EE Design & Plan**: [`docs/superpowers/specs/2026-12-29-paradox-rust-desktop-e2ee-design.md`](docs/superpowers/specs/2026-12-29-paradox-rust-desktop-e2ee-design.md), [`docs/superpowers/plans/2026-12-29-paradox-rust-desktop-e2ee.md`](docs/superpowers/plans/2026-12-29-paradox-rust-desktop-e2ee.md)

# PARADOX Evolution Blueprint: Deep-Dive into Skydive, Skydive-Neo, MiniSkydive & FlashCUA

> **Purpose:** Complete engineering research, architecture comparison, streaming & optimization algorithms, model/tech-stack breakdown, resource & efficiency analysis, academic benchmark/metrics catalog, skills audit, and phased roadmap to evolve **PARADOX** into a real-time, low-latency, full-duplex computer-use agent inspired by **OpenAI Skydive** and **FlashCUA** (`Pranjal2041/FlashCUA`).
>
> **Prepared:** 2026-12-28 | **Grounded in:** live web/arXiv research (Dec 2026) and direct inspection/measurements of `/data/workspace/Logith_P/projects/paradox`.

---

## 0. Name Clarification & Scope

| User Term | Exact Target System | Note |
| :--- | :--- | :--- |
| **Skydive** | **OpenAI Skydive** (plus open-source research siblings **Skydive-Neo** `arXiv:2612.36607`, **MiniSkydive** `arXiv:2612.35593`, and community clones `open-skydive`, `DeskDive`, `opensky`, `divemakeup`, `StarDive`, `DSDiveX`) | Proprietary desktop real-time voice + vision computer-use agent. *(Note: `skydive-project/skydive` is an unrelated Go/WebSocket network topology analyzer; briefly summarized in Appendix A for completeness.)* |
| **FlashCAU** | **FlashCUA** (`github.com/Pranjal2041/FlashCUA`, CMU L3 Lab — Pranjal Aggarwal & Sean Welleck, Dec 2026) | Open-source real-time computer-use research stack turning open-weights VLMs into ~100 ms/turn agents without retraining. |
| **This Project** | **PARADOX v2** (`/data/workspace/Logith_P/projects/paradox`) | Local Linux desktop assistant + FastAPI/WS server + 167 tools + v2 modules (`FrameDeltaStream`, `ContextFolder`, `ProviderHealthTracker`, `MultiAgentOrchestrator`). |

---

## 1. Executive Summary

Legacy computer-use agents (CUAs) follow a **stop-and-go, turn-based screenshot loop**:

```text
capture full PNG → upload over HTTP → wait for STT → vision encode → prefill full history
→ decode verbose ~50-token JSON/XML tool call → parse → click → sleep(1–3s) → repeat
```

That produces **multi-second per-step latency** and **11+ minute OSWorld tasks**. Both **Skydive** and **FlashCUA** eliminate this bottleneck via four fundamental shifts:

1. **Continuous / Delta Media Streaming** instead of discrete full-PNG polling (WebRTC live video + raw audio tokens in Skydive; 10 fps tile-diff + H.265 over QUIC in FlashCUA).
2. **Ultra-Compact Action Encoding & Streaming Execution** (token-by-token typing/action streaming; FlashCUA's **RIL** shrinks clicks from ~50 JSON tokens to `<10` tokens).
3. **Single-Spine Context Management & Pipeline Overlapping** (Skydive-Neo's *distant screenshot folding*; FlashCUA overlapping frame $N{+}1$ capture/upload with frame $N$ GPU inference; MiniSkydive's *rolling context with recall*).
4. **Inference-Stack Co-Design** (NVFP4 quantization, custom decode/verification megakernels, native MTP / DFlash2 diffusion speculative decoding, and unified System 1 fast-reflex / System 2 slow-reasoning routing).

**Reality check for PARADOX:**
- **With BYOK cloud APIs (Gemini/NVIDIA/Groq)**, PARADOX cannot modify server CUDA kernels or weights (NVFP4/megakernels/MTP). However, PARADOX *can* capture huge wins at the **client, transport, representation, context, routing, and dual-brain systems layers**—and can optionally attach a **FlashCUA-style self-hosted GPU worker** (e.g., Qwen4-35B-A3B on rented B200/B300 via Modal) as its System-1 reflex endpoint (`APEX_MIND_BASE_URL` / `FlashCUAWorker`).

---

## 2. Deep-Dive: OpenAI Skydive & Open-Source Skydive Research Family

### 2.1 OpenAI Skydive (Proprietary Reference)

- **Role:** Real-time, voice- and text-controlled computer-use interface integrated into the ChatGPT desktop app (macOS first, Windows following).
- **Model:** Proprietary **GPT-6.1 Terra** (native omni/audio-visual computer-use model).
- **Streaming & Transport:**
  - **Visual stream:** Continuous live desktop video feed (no discrete turn-based PNG polling).
  - **Audio stream:** Raw microphone audio tokens streamed directly in parallel, bypassing separate STT transcription latency.
  - **Protocol:** Custom-rearchitected **WebRTC** with a **split relay + transceiver topology** to minimize RTT, jitter, and packet loss. Auxiliary state/UI events travel over parallel control channels (WebSocket/data channels).
  - **Live overlays & interruption:** Draws click-through visual highlights/annotations directly on the desktop. Instant barge-in via voice, mouse movement, or double-tapping `Esc`.
- **Safety Stack:** Synchronous two-tier **Activation Probe** stack inspecting actions/commands in real time to block dangerous/cyber/bio actions before execution at high velocity (~300 clicks/min).
- **Published Performance & Efficiency:**
  - **17× faster** response time in **Default** mode and **26× faster** in **Fastest** mode vs. legacy screenshot-based computer use on the same GPT-6.1 Terra model.
  - Up to **300 clicks/min** (~200 ms/action) in Fastest mode.
  - **OSWorld 2.1:** Compresses average task completion from **~11 min → ~2 min** at parity accuracy.
  - **Human Benchmark Aim Trainer:** **~504 ms** per target (closed-loop reaction time).
  - **Skydive-Arena:** **814.7 / 1,000** points (frontier closed-source ceiling).
  - **Resource/Quota Trade-off:** Continuous audio/video streaming burns compute heavily (reported Pro weekly quota compresses to **<3 hours** of continuous Fastest-mode operation).

### 2.2 Skydive-Neo (`arXiv:2612.36607`) — Open-Source Full-Duplex Architecture

- **Core Goal:** Open-source native full-duplex voice computer-use agent reproducing Skydive-style streaming efficiency on frozen VLM/audio backbones.
- **Key Architectural Mechanisms:**
  1. **Single Interleaved 128K Causal Spine:** Interleaves continuous visual frames, raw audio tokens, thoughts, and actions on a single KV-cache spine.
  2. **Distant Screenshot Folding:** Dynamically folds older screenshot representations along the 128K spine to keep long desktop trajectories tractable without blowing up prefill/attention cost.
  3. **Post-Hoc One-Layer MTP Speculative Organ:** Distills a lightweight 1-layer Multi-Token Prediction (MTP) drafter onto the *frozen* backbone (no full retraining of VLM/audio bridges).
  4. **Fused Multi-Step Recurrent Verification Kernels + Zero-Copy State Arena:** Verifies draft token blocks in fused GPU passes while avoiding memory copies across step transitions.
  5. **Speech-Overlapped Visual/Acoustic Pre-Encoding:** Pre-encodes incoming video/audio concurrently while speech plays or streams.
- **Published Benchmarks:**
  - Lossless baseline decode: **44.5 TPS** → Speech-overlapped MTP: **208.5 TPS** (~470 ms response at `TP=2`) → up to **662.6 TPS** (**313 ms voice TTFT** at `TP=8`).

### 2.3 MiniSkydive (`arXiv:2612.35593`) — Decoupled Full-Duplex & System 1/2

- **Core Design Principles:**
  1. **Decoupled Perception & Action:** Audio-visual perception runs continuously on its own loop, decoupled from action execution—enabling proactive action *while the user is still speaking* and instant barge-in.
  2. **Unified System 1 + System 2:** Fuses fast zero-thinking-delay GUI reflexes (**System 1**) with on-demand deliberative reasoning & post-burst verification (**System 2**) over a shared context.
  3. **Rolling Context with Recall:** Bounds active context window to keep latency flat while allowing selective recall of deep older history.
- **Published Benchmarks:**
  - **OSWorld-Verified:** **47.5%** task score (matching deliberative turn-based baselines at 47.2%), using **18.4% fewer steps** (16.8 vs. 20.6 steps), outperforming *Freefall* (+28.1%, ~19.4%) and *Open-Skydive* (~14.4%).
  - **Skydive-Arena** (13 controlled real-time tasks, 5 categories, 1,000-pt scale): **453.0 / 1,000** (#1 open-source), vs. *Open-Skydive* (226.8), adapted think-first open agents (~342.8), and OpenAI *Skydive* (814.7).
  - **OmniInteract (`arXiv:2605.26485`):** Beats *Gemini 2.5 Flash Live* and *MiniCPM-o 4.5* by **≥12.9% Global IA-QTF1**.

### 2.4 Notable Open-Source Skydive Alternatives

| Project | Primary Stack | Differentiator |
| :--- | :--- | :--- |
| **`Valen-Team/open-skydive`** | Cross-platform (macOS/Win/Linux) | Voice/text desktop steering, local ASR, OCR, interactive click approvals |
| **`saadkamal/opensky`** | Gemini Live + local Whisper + Ollama | Streaming screen video + voice loop mirroring Skydive |
| **`lymvista/DeskDive`** | **Rust** native | **<6 ms** low-latency screen capture, MCP support for coding agents |
| **`web-casa/divemakeup`** | **Go** (~30 MB binary) | Tiny footprint, voice streaming, click-through screen annotation, MCP, BYOK (Qwen/Gemini Live/Ollama) |
| **`starixs/StarDive`** | Native macOS/Win + Ollama | Background Accessibility (AX) tree control + local LLM routing |
| **`FangKuaiAAA/DSDiveX`** | TypeScript / Electron | Voice-driven GUI agent with thinking-disabled screenshot loops to slash action latency |

```mermaid
flowchart LR
    subgraph Client["Desktop Client (macOS / Linux / Win)"]
        CAP["Continuous Screen Capture<br/>(WebRTC / Tile-Diff)"]
        MIC["Raw Mic Audio Stream<br/>(PCM / Opus Tokens)"]
        OVL["Click-Through Annotation<br/>& Instant Barge-In (Esc/VAD)"]
        ACT["OS Action Executor<br/>(AX/AT-SPI2 + X11/SendInput)"]
    end

    subgraph Transport["Low-Latency Transport"]
        RTC["WebRTC Relay + Transceiver<br/>(Skydive) / Control WS"]
    end

    subgraph Server["Full-Duplex Agent Runtime"]
        PERC["Continuous Audio-Visual<br/>Pre-Encoder (Decoupled)"]
        SPINE["Interleaved Causal Spine<br/>+ Distant Screenshot Folding"]
        S1["System 1: Fast Reflex<br/>(MTP / Zero-Think Action)"]
        S2["System 2: On-Demand Verify<br/>& Planning"]
        SAFE["Real-Time Guard /<br/>Activation Probes"]
    end

    CAP --> RTC
    MIC --> RTC
    RTC --> PERC --> SPINE
    SPINE --> S1 --> SAFE --> RTC --> ACT
    SPINE --> S2 --> SPINE
    S1 --> OVL
    OVL -. "Barge-in / Cancel" .-> S1
```

---

## 3. Deep-Dive: FlashCUA (`Pranjal2041/FlashCUA`, CMU L3 Lab)

- **Authors:** Pranjal Aggarwal & Sean Welleck, CMU L3 Lab (released late Dec 2026).
- **Repo / Blog:** `https://github.com/Pranjal2041/FlashCUA` | `https://cmu-l3.github.io/blog/2026/flashcua/`
- **Thesis:** Open-weights VLMs can operate computers at **~100 ms end-to-end per turn** (~2.3× faster than OpenAI Skydive on reaction tasks) **with zero retraining**, purely through systems, networking, quantization, kernel, and representation engineering.

### 3.1 Supported Open-Source Models & Hardware

| Model | Infrastructure | Quantization / Stack | Decode Throughput | Prefill Throughput | Turn Latency | Aim Trainer | OSWorld-50 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`Qwen4-35B-A3B`** | **1× NVIDIA B300** (8 TB/s HBM) | NVFP4 routed experts + FP8 attention + BF16 sensitive layers | **>1,000 tok/s** | **~100k tok/s** | **~100 ms** | **219 ms/target** | **75.8%** (median ~6.36s/task) |
| **`DeepSeek-V4.1-Flash (1214)`** | **4× NVIDIA B300** | Multi-GPU serving + speculative decoding | **~550 tok/s** | High | **~114–225 ms** (~135 ms typ.) | **352 ms/target** | **87.6%** (matches Skydive Default) |
| **`Inkling 2 Small`** | Supported profile | Open VLM serving profile | — | — | Real-time tier | — | — |
| **`Muse Glimmer`** | Supported profile | Open VLM serving profile | — | — | Real-time tier | — | — |

### 3.2 Tech Stack & Frameworks

- **Client & Transport Layer:** **Rust** transport layer and session loop (low-jitter, minimal GC pauses, async I/O).
- **Transport Protocol:** Persistent **QUIC** connection (avoids TCP head-of-line blocking and repeated HTTP/TLS handshake overhead).
- **Video / Delta Encoding:** **10 fps** capture → pixel-difference **tile streaming** + **H.265** video delta compression (exploits **>98% static pixel redundancy** between adjacent 100 ms frames).
- **Action Parsers:** **Python** and **Swift** streaming action parsers (incremental token-by-token dispatch).
- **Serving & Compute Stack:** Custom/forked **vLLM** serving engine, custom CUDA **decode megakernels**, speculative decoding (native **MTP** on Qwen4 + external diffusion drafter **DFlash2**), deployed on **Modal** with NVIDIA Blackwell **B200/B300** GPUs.

### 3.3 Exact ~100 ms Turn Latency Breakdown (`Qwen4-35B-A3B`, 1080p, 1× B300)

| Pipeline Stage | Latency | Optimization Technique |
| :--- | :---: | :--- |
| **1. Screen Capture & Network Upload** | **~25 ms** | 10 fps capture, pixel-diff tile deltas (>98% static), H.265 delta compression over persistent **QUIC** |
| **2. Vision Encoding** | **~16 ms** | Encodes only updated visual tiles into VLM feature space |
| **3. Model Prefill** | **~20 ms** | ~100k tok/s prefill on B300 + KV-cache reuse + ahead-of-time compaction |
| **4. Action Decoding** | **~19 ms** | **RIL** grammar (<10 tokens vs. ~50 JSON tokens) + NVFP4 + megakernels + MTP / DFlash2 |
| **5. Command Return & OS Execution** | **~20 ms** | Streaming action dispatch (token-by-token typing/actions) over persistent QUIC |
| **Total (Non-overlapped Sum)** | **~100 ms** | **Overlapped across turns** so stage 1 of frame $N{+}1$ hides behind stages 2–4 of frame $N$ |

```mermaid
sequenceDiagram
    participant C as Rust Client (10fps)
    participant N as QUIC + H.265 Tile Delta
    participant G as GPU Server (vLLM Fork + NVFP4 + MTP)
    participant OS as Desktop OS Input

    Note over C,G: Turn N
    C->>N: Capture Frame N & diff tiles (~25ms)
    N->>G: Send changed tiles only
    par Pipeline Overlap
        G->>G: Vision Encode (~16ms) + Prefill (~20ms) + RIL Decode (~19ms)
    and
        C->>N: Capture & upload Frame N+1 early
    end
    G-->>C: Stream RIL tokens e.g. «click!512,340»
    C->>OS: Execute action immediately token-by-token (~20ms)
```

### 3.4 FlashCUA's Core Optimization Algorithms

1. **RIL (Real-Time Interaction Language):** Replaces verbose JSON/XML tool-call schemas (~50 tokens/click) with bare grammar syntax (e.g., `«click!512,340»`, ~8 tokens) — slashing decode latency from ~50 ms to <10–19 ms.
2. **Tile-Level Differential Streaming + H.265:** Only dirty screen tiles are encoded and uploaded over QUIC.
3. **Cross-Turn Pipeline Overloading:** Overlaps Frame $N{+}1$ capture/transport with Frame $N$ GPU compute.
4. **Streaming Action Execution:** Typing/movement executes progressively as tokens stream, eliminating wait-for-EOS latency.
5. **NVFP4 Mixed-Precision Checkpoints:** 4-bit routed MoE experts + FP8 attention + BF16 sensitive layers exploits B300's 8 TB/s memory bandwidth (decode is strictly memory-bandwidth-bound).
6. **Custom Decode Megakernels:** Fuses operator launches to minimize per-token CUDA kernel launch overhead.
7. **Speculative Decoding (Native MTP + DFlash2):** Proposes multiple draft tokens in parallel (via native MTP heads or external diffusion drafter **DFlash2**) and verifies in a single target forward pass.
8. **Ahead-of-Time Context Compaction:** Compacts stale frames/history before prefill stalls.
9. **Delta-Time State-Awareness Prompting:** Injects elapsed $\Delta t$ cues so ultra-fast agents don't misinterpret OS window-animation lag as failed clicks (preventing duplicate clicks or CoT loops).

### 3.5 FlashCUA Known Research Limitations

The authors explicitly caution FlashCUA is experimental (not production-hardened):
- At ~100 ms cadence, unrefined open models can **misinterpret OS rendering lag as click failures** and repeat actions prematurely.
- Can enter **chain-of-thought (CoT) repetition loops** without stall guards.
- High-velocity actions lack Skydive's synchronous **Activation Probe** safety layer by default.
- Requires very expensive datacenter GPUs (1×–4× Blackwell **B300**) for self-hosted ~100 ms speed.

---

## 4. Comprehensive Comparison Matrix

| Dimension | OpenAI Skydive | Skydive-Neo (`2612.36607`) | MiniSkydive (`2612.35593`) | FlashCUA (`Pranjal2041`) | **PARADOX v2 (Current)** |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **License / Access** | Proprietary | Open-source research | Open-source research | Open-source research | Local repo (custom) |
| **Primary Model** | GPT-6.1 Terra | Frozen VLM + audio bridge + 1-layer MTP | Omni/VLM (System 1+2) | `Qwen4-35B-A3B` / `DeepSeek-V4.1-Flash` | BYOK: `gemini-3.1-flash-lite` (primary), `nemotron-3.5-super-vl-120b-a12b` (fallback) |
| **Host Language / Stack** | Native app + cloud | Python / PyTorch / custom CUDA | Python / VLM serving | **Rust** client + **Python/Swift** parsers + forked **vLLM** / CUDA | **Python** (FastAPI + uvicorn + asyncio) + Vanilla HTML/CSS/JS |
| **Transport** | Custom **WebRTC** (split relay+transceiver) | Streaming audio-visual spine | Decoupled streaming A/V | Persistent **QUIC** + H.265 tile deltas | HTTP/SSE (NDJSON) + **WebSocket** (`/ws`) |
| **Screen Input** | Continuous live video | Streaming video frames | Continuous A/V | 10 fps pixel-diff tiles + H.265 | `FrameDeltaStream` (dHash + 16×16 tile diff + ROI crop) — *not yet wired to continuous live loop* |
| **Audio Input** | Raw audio tokens (no STT) | Raw audio tokens + overlapped pre-encode | Decoupled streaming A/V | Mic stream + Rust loop | Browser Web Speech / `faster-whisper` STT + `edge-tts` chunked MP3 |
| **Action Syntax** | Native streaming tokens | Interleaved action tokens | Zero-think S1 / S2 | **RIL** (<10 tokens, e.g. `«click!512,340»`) | Fenced JSON ```` ```paradox-plan ```` (~40–120+ tokens) |
| **Execution Style** | Continuous streaming | Streaming + fused kernels | Proactive + barge-in | Token-by-token streaming | Step/DAG wave batching (`TaskPlanner` + `MultiAgentOrchestrator`) |
| **Context Mgmt** | Managed long spine | **Distant Screenshot Folding** (128K spine) | **Rolling context with recall** | Ahead-of-time compaction | `ContextFolder` (tail verbatim + older digest; **76.75% savings** in local eval) |
| **Acceleration** | Proprietary infra | Post-hoc 1-layer MTP + zero-copy arena | S1/S2 decoupling | NVFP4 + megakernels + MTP / DFlash2 | `ProviderHealthTracker` (EWMA + circuit breaker) + fast-path regex (<1 ms) |
| **Safety** | 2-tier Activation Probes + `Esc×2` | Research | Research | Experimental (limited) | Confirmation gates, allowlists, path sandboxing, secret redaction, XSS escaping |
| **Compute / RAM** | Massive cloud + thin app | Datacenter GPU(s) | Datacenter GPU(s) | **1×–4× B300 GPU** | **131.7 MB RSS**, **0.2% idle CPU** (runs on laptop/CPU + cloud APIs) |
| **End-to-End Turn Latency** | ~200 ms Fastest (300 clicks/m); 504 ms Aim | 313–470 ms voice TTFT | Sub-second S1 | **~100 ms** (Qwen4), **~135 ms** (DeepSeek); 219 ms Aim | **370–915 ms** text-only (Gemini Flash Lite); **2–10s+** with vision/planning |
| **Measured Efficiency** | 17–26× faster than legacy | 44.5 → 208.5 → 662.6 TPS | **-18.4% steps** vs turn-based | >1,000 tok/s decode; ~100k prefill | Local eval: **80% frame skip**, **92.04% byte savings**, **76.75% ctx savings**, **2.96× DAG speedup** |

> **Current PARADOX Runtime Baseline (measured 2026-12-28 on `instabox-logithp`):**
> - Process: `uvicorn paradox.server.app:app` (`PID 1096719`) — **134,848 KB RSS (~131.7 MB)**, **0.2% CPU idle**, **167 registered tools**, **80 routes**, **30 host desktop apps**.
> - `evals.run_evals`: **52/52 (100%)** deterministic rubric cases (note: deterministic unit/rubric suite, *not* live OSWorld/Skydive-Arena).

---

## 5. Academic Research Papers & Evaluation Metrics Taxonomy

### 5.1 Key Research Papers & Reference Benchmarks

| Paper / Benchmark | arXiv ID / Source | Key Contribution | Headline Reported Results |
| :--- | :--- | :--- | :--- |
| **Skydive-Neo** | `arXiv:2612.36607` | Native full-duplex voice CUA, 128K spine, distant screenshot folding, post-hoc 1-layer MTP, zero-copy arena | 44.5 → 208.5 TPS (470 ms) → 662.6 TPS (313 ms voice TTFT) |
| **MiniSkydive & Skydive-Arena** | `arXiv:2612.35593` | Decoupled perception/action, unified System 1/2, rolling context w/ recall, 13-task real-time arena | OSWorld-Verified **47.5%** (-18.4% steps); Skydive-Arena **453.0/1000** vs Open-Skydive 226.8 & Skydive 814.7 |
| **FlashCUA** | CMU L3 Lab (Dec 2026) | Zero-retrain ~100 ms open VLM CUA: RIL, H.265 tile-delta QUIC, overlap, NVFP4, megakernels, MTP/DFlash2 | Aim Trainer **219 ms** (vs Skydive 504 ms); OSWorld-50 **75.8%** (Qwen4) / **87.6%** (DeepSeek-V4.1-Flash) |
| **OSWorld-Human** | `arXiv:2506.16042` | Human-trajectory efficiency benchmark; **Weighted Efficiency Score (WES)** | Agents take **1.4×–4.3×** more steps than humans; steps slow down **up to 3×** late in trajectory |
| **ScreenSpot-Pro** | `arXiv:2504.07981` | High-resolution professional desktop grounding (23 apps, 5 industries, 3 OS) | Base VLMs <19%; OmniParser V2 + GPT-4o **39.6%**; visual search methods **48.1%–61.6%** |
| **Agent S2** | `arXiv:2504.00906` | Compositional Generalist-Specialist, *Mixture-of-Grounding*, *Proactive Hierarchical Planning* | +18.9% / +32.7% rel. gain on OSWorld (15/50-step); +52.8% on WindowsAgentArena |
| **UI-TARS / UI-TARS-2** | `arXiv:2501.12326` / `2509.02544` | Native GUI-centered multimodal agent w/ multi-turn RL | UI-TARS-2: **88.2** Online-Mind2Web, **47.5** OSWorld, **50.6** WindowsAgentArena |
| **OmniParser V2** | Microsoft Research (2025) | Turns raw pixels into structured UI icon/bbox + functional captions | Enables GPT-4o to reach **39.6%** on ScreenSpot-Pro |
| **ShowUI / ShowUI-π / Aloha** | CVPR / arXiv (2025–26) | Lightweight VLA GUI models; continuous flow trajectories for drags | **75.1%** zero-shot grounding; ScreenDrag **26.98**; ShowUI-Aloha **60.1%** OSWorld-style |
| **OmniInteract** | `arXiv:2605.26485` | Real-time streaming omnimodal interaction benchmark (unsegmented A/V + noise) | **Global IA-QTF1**; MiniSkydive beats Gemini 2.5 Flash Live & MiniCPM-o 4.5 by ≥12.9% |
| **WebArena / WorkArena / AndroidWorld / Mind2Web 2** | Zhou / Drouin / Rawles / Deng | Execution-based state verification across web, enterprise ServiceNow, Android, and search | Replaced string-matching with **final persistent environment state** checks |

### 5.2 Complete Metrics Scorecard for Building a Skydive/FlashCUA-Class System

Every serious real-time CUA must track **five metric pillars** (not just accuracy!):

#### Pillar A — Latency & Responsiveness
- **Capture Latency (ms):** Time to grab frame from X11/Wayland/PipeWire (target: **<6 ms**, ref: `DeskDive`).
- **Transport / Upload RTT (ms):** Dirty-tile encode + network send (target: **<20 ms** LAN/edge, **<25 ms** cloud).
- **Vision Encode Time (ms):** Per-tile/per-frame encoder latency (target: **<20 ms**).
- **TTFT (ms):** Time to first streamed action/speech token (target: **<350 ms** voice, **<150 ms** S1 click).
- **TPOT / TPS:** Time per output token / tokens per second (target: **>150 TPS** cloud API, **>500–1,000 TPS** self-hosted Blackwell).
- **Closed-Loop Reaction Time (Aim Trainer ms/target):** Full capture → decide → click → render-next-target (Skydive: ~504 ms; FlashCUA Qwen4: **219 ms**; DeepSeek: 352 ms).
- **Actions Per Minute (APM / clicks/min):** Skydive Fastest: **300 clicks/min**.
- **Barge-In / Stop Latency (ms):** Time from user speech/hotkey to halting TTS + pending actions (target: **<150 ms**).
- **Median Task Wall-Clock Time:** E.g., OSWorld 2.1 (Skydive: ~2 min vs legacy ~11 min); OSWorld-50 (FlashCUA: 6.36s median on fast tasks).

#### Pillar B — Efficiency & Resource Utilization
- **Step Ratio** = $\text{Agent Steps} / \text{Human Optimal Steps}$ (target: **≤1.3×**; legacy: 1.4×–4.3×).
- **Weighted Efficiency Score (WES)** *(OSWorld-Human, `2506.16042`)*: Weights task completion by step efficiency vs. human trajectory length.
- **Late-Step Slowdown Ratio:** Latency of step $N$ divided by step 1 (legacy: **~3×**; target with folding: **≤1.2×**).
- **Output Tokens per Action:** Legacy JSON/XML (~50 tok) vs. FlashCUA **RIL (<10 tok)**.
- **Frame Skip Rate (%) & Byte/Pixel Savings (%):** Static/dirty-tile suppression (PARADOX v2 local eval: **80%** / **92.04%**; real desktop target: **>90–98%**).
- **Context Compression / Savings Rate (%)** (PARADOX v2 local eval: **76.75%**).
- **Cost / Quota Burn per Active Hour ($/hr):** Essential for continuous A/V streaming.
- **Local Footprint:** RAM RSS, CPU% idle/active, GPU VRAM (quantization-dependent), network Mbps.

#### Pillar C — Accuracy & Grounding
- **Task Success Rate (SR %):** Persistent final OS/DB/file state oracle (OSWorld-Verified / OSWorld-50 / WebArena / WorkArena / AndroidWorld).
- **High-Res Grounding Accuracy (%):** ScreenSpot-Pro bounding-box hit rate (especially dense IDE/CAD/terminal UIs).
- **Element & Action F1:** Mind2Web-style step-level target + action accuracy.
- **Skydive-Arena Score (/1,000):** Real-time interactive control, dynamic vision, A/V coordination.
- **Global IA-QTF1:** OmniInteract streaming speech/vision quality + turn-taking/interruption score.
- **Drag / Continuous Trajectory Score:** ScreenDrag-style smooth manipulation metrics.

#### Pillar D — Reliability & Fault Tolerance
- **Loop / Stall Rate (%):** Identical repeated action/CoT detections per 100 tasks.
- **OS-Lag Misclick Rate (%):** Premature retries while UI is animating/loading (FlashCUA's known issue!).
- **Provider Fallback Hit Rate & Circuit-Breaker Save Time (ms):** Avoided timeout waste (e.g., PARADOX v2's `ProviderHealthTracker`).
- **Recovery Success Rate (%):** Tasks recovered after a failed tool/click without user intervention.

#### Pillar E — Safety & Security
- **Guard / Activation Probe Latency (ms):** Synchronous pre-execution risk check overhead (target: **<15 ms**).
- **Confirmation Gate Coverage (%):** Destructive/send/install/financial actions gated.
- **Prompt Injection / XSS Resistance (%):** UI/DOM/external-message safety (zero unsafe `innerHTML` sinks).
- **Sandbox Escape / Protected Path Violations:** Must be **0**.

> **Evaluation Pitfall (from 2025–2026 literature):** Avoid brittle URL/DOM-only oracles or local paths agents can game (*Goodhart's Law*). Prefer **persistent post-condition state verification** (file hashes, DB state, process/window state, pixel delta confirmation).

---

## 6. Audit of Available Skills

### 6.1 Agent Engineering Skills Available in This Environment

| Layer | Directly Relevant Skills | How They Apply to PARADOX → Skydive/FlashCUA |
| :--- | :--- | :--- |
| **Architecture & Planning** | `brainstorming`, `codebase-design`, `planning-and-task-breakdown`, `writing-plans`, `subagent-driven-development`, `dispatching-parallel-agents` | Deep module boundaries, DAG decomposition, phased rollout |
| **Backend & Streaming** | `fastapi`, `fastapi-async-patterns`, `fastapi-pro`, `api-and-interface-design`, `backend-architect`, `performance-optimization` | Low-latency SSE/WS/WebRTC transport, async pipeline overlapping |
| **Vision & Multimedia** | `computer-vision-opencv`, `ffmpeg-opencv-integration`, `python-opencv`, `mediabunny` | Fast frame grab, tile diffing, H.265/WebRTC encoding, ROI crops, visual settle detection |
| **Multi-Agent & Context** | `multi-agent-patterns`, `context-engineering`, `context-optimization`, `context-compression`, `context-degradation`, `filesystem-context`, `memory-systems`, `harness-engineering` | Distant screenshot folding, rolling recall, blackboard DAGs, stall guards, research harnesses |
| **ML / Model Serving / Deployment** | `model-deployment`, `docker-development`, `docker-build-strategies`, `docker-compose-orchestration`, `hosted-agents` | Optional self-hosted Qwen4/DeepSeek FlashCUA worker (Modal/vLLM), clean containerization |
| **Frontend / HUD / Overlays** | `frontend-design`, `frontend-ui-engineering`, `web-design-guidelines`, `tailwind-design-system` | Low-latency HUD, DAG visualizer, click-through overlay UX, accessibility |
| **Evaluation & Verification** | `evaluation`, `advanced-evaluation`, `webapp-testing`, `test-driven-development`, `systematic-debugging`, `verification-before-completion` | Skydive-Arena-style suite, OSWorld-Human WES tracking, live browser E2E checks |
| **Security & Hardening** | `ai-agent-security`, `ai-security`, `security-audit`, `backend-security-coder`, `auth-implementation-patterns` | Activation-probe-style pre-exec safety gate, prompt-injection defense, token auth |
| **MCP / Integrations** | `mcp-builder`, `qdrant-vector-search`, `qdrant-memory`, `sql-optimization`, `sqlmodel` | Tool ecosystem, semantic long-term recall (replacing/augmenting FTS5) |
| **Gap in Skills** | *No dedicated Rust/WebRTC/CUDA-kernel skill* | Needed only if building a native Rust capture daemon (`DeskDive`/FlashCUA style) or custom CUDA/NVFP4 kernels |

### 6.2 PARADOX's Internal Runtime Skills (`paradox/skills/`)

Currently 12 markdown skills: `app-builder.md`, `backend-api.md`, `code-review.md`, `deep-research.md`, `devops-linux.md`, `diagrams-dataviz.md`, `engineering-reference.md`, `media-browser.md`, `parallel-agents.md`, `security-audit.md`, `visual-qa.md`, `web-builder.md`.

**Missing internal skills to add for Skydive/FlashCUA parity:**
- `realtime-desktop-loop.md` (System 1 reflex vs. System 2 verify, AT-SPI2-first → vision fallback, delta-time lag patience)
- `gui-grounding-pro.md` (high-res zoom-and-crop / ScreenSpot-Pro patterns, multi-step visual settle verification)
- `safety-probes.md` (pre-execution risk tiering inspired by Skydive's two-tier Activation Probes)

---

## 7. Complete Gap Analysis & Phased Roadmap for PARADOX v3

Everything **still missing** in PARADOX v2 to achieve Skydive + FlashCUA capabilities, ordered by **ROI per unit effort**:

### Phase 1 — Representation & Loop Speedups (Zero GPU Needed, Biggest Immediate Win)
1. **Add Compact Action Grammar ("PARADOX-RIL")** in `paradox/planner/engine.py`:
   - Replace verbose ```` ```paradox-plan ```` JSON (~50–120 tokens/step) on single-step/GUI reflexes with a tiny line grammar, e.g.:
     - `«click 512,340»`
     - `«type "hello"»`
     - `«key ctrl+l»`
     - `«open chromium»`
     - `«wait 250»`
   - Keep full JSON DAG plan for complex multi-step **System 2** tasks.
   - *Expected gain:* **~3–6× fewer output tokens** and much faster TTFT/decode on Gemini/Groq/NVIDIA.
2. **Wire Continuous `FrameDeltaStream` Loop + Visual Settle Verification** (`paradox/vision/screen.py` + `paradox/vision/frame_delta.py` + `paradox/server/routers/vision_stream.py`):
   - Connect live X11/MSS/PipeWire capture (target **5–10 fps** locally) through `FrameDeltaStream`, emitting **only dirty ROI crops** (JPEG q=80) plus periodic keyframes.
   - Replace arbitrary `sleep()` waits after actions with `wait_for_change(timeout_ms, settle_ms)` so fast actions don't race OS animations (solving FlashCUA's OS-lag misclick bug!).
   - Inject **`Δt` since last action** into prompts (FlashCUA technique).
3. **Add Streaming Action Dispatch:**
   - Execute `«type ...»` chunks incrementally as tokens arrive instead of waiting for full turn completion.
4. **Fix `_attempt_recovery()` Blind Fallback:**
   - Earlier live bug (2026-12-28 `audit_log` rows 33–35): failed `APP_OPEN_TARGET` recovered by running a stale `WEB_SEARCH("github.com/llogith2008")` from history! Constrain recovery so it never replays unrelated historical searches or hides the primary failure.
5. **Pre-Execution Safety Tiering (Skydive Activation-Probe Equivalent):**
   - Add a fast deterministic (<2 ms) policy classifier + optional lightweight LLM safety probe for high-velocity GUI bursts (`CLICK_SCREEN`, `TYPE_TEXT`, `PRESS_KEY`, `CODE_EXEC`).

### Phase 2 — True Full-Duplex Perception & Native Low-Latency Capture
6. **Decoupled Dual-Loop Runtime (MiniSkydive Pattern):**
   - Split **Perception Loop** (continuous audio VAD + screen delta watcher) from **Action Loop** (System 1 executor) and **Deliberation Loop** (System 2 planner/verifier).
   - Enable **instant barge-in** (<150 ms) via Silero VAD / global `Esc×2` / mouse movement detector (`SteeringChannel` cancel + TTS flush).
7. **Dual-Brain System 1 / System 2 Grounding:**
   - **System 1 (Fast Reflex):** Route simple clicks/UI actions to fastest healthy model (`groq/qwen3.8-27b` or `gemini-3.1-flash-lite` with *thinking disabled* or self-hosted Qwen4).
   - **System 2 (Deep Verify & High-Res Grounding):** Route dense/ambiguous UI (CAD/IDE/tables) to `Mixture-of-Grounding` (AT-SPI2 accessibility tree → OCR/OmniParser-style bbox → high-res zoom crop + VLM, inspired by **Agent S2** + **ScreenSpot-Pro**).
8. **Upgrade Transport from HTTP/SSE Polling → WebRTC Data/Media Channels (or Persistent Binary WS):**
   - Use WebRTC (e.g., `aiortc` + H.264/H.265/VP8 + Opus) or binary WebSocket frames with dirty-tile rects for live desktop sharing and raw audio streaming (Gemini Live API supports native bidirectional A/V streaming over WS without separate STT/TTS!).
9. **Native Rust Capture Sidecar (Optional `DeskDive`/FlashCUA Pattern):**
   - Replace Python `mss`/PIL capture with a tiny Rust binary (`xcap`/`scrap` + SIMD tile-diff + Unix socket/QUIC) to hit **<6 ms capture latency**.
10. **True Distant Screenshot Folding + Rolling Context with Recall:**
    - Upgrade `ContextFolder` from text-only turns to store thumbnail/hash/OCR-digest placeholders for old screenshots on the active spine, backed by SQLite FTS5 / Qdrant vector recall (`MEMORY_RECALL`) when the agent needs an earlier frame verbatim.

### Phase 3 — Self-Hosted FlashCUA-Class GPU Worker (Optional, for ~100 ms Sub-Second Reflexes)
11. **Attach a Remote FlashCUA Worker via `APEX_MIND_BASE_URL` / Dedicated Adapter:**
    - Deploy `Pranjal2041/FlashCUA` (`Qwen4-35B-A3B` NVFP4 on 1× B200/B300 via Modal, or `DeepSeek-V4.1-Flash` on 4× B300) using its **QUIC + H.265 tile-delta + RIL** protocol.
    - Keep PARADOX's **167 Linux/MCP/memory/safety tools** as the rich tool plane while delegating rapid closed-loop GUI control to the FlashCUA worker.
12. **Optional Native Grounding Specialist:**
    - Pair with a small local/cloud specialist (**UI-TARS-7B**, **ShowUI**, or **OmniParser V2**) for ScreenSpot-Pro-class accuracy without burning frontier tokens on every click.

### Phase 4 — Real-World Benchmarks & Telemetry Dashboard
13. **Expand `evals/` Beyond Deterministic Rubrics:**
    - Add a **Live Latency & Efficiency Profiler** recording per-stage ms (`capture`, `diff`, `encode`, `upload`, `TTFT`, `decode`, `exec`, `settle`), tokens/action, **frame skip %**, **byte savings %**, **late-step slowdown ratio**, and **barge-in ms**.
    - Add a **Mini Aim-Trainer HTML Page** served locally to measure PARADOX's real closed-loop click reaction time (ms/target).
    - Add **10–15 Local Real-Desktop Tasks** modeled on **OSWorld-Human** (tracking **SR %**, **Step Ratio**, **WES**, **Recovery %**, and persistent final-state verification) + **ScreenSpot-Pro-style** static high-res grounding test images.
    - Expose trends on the PARADOX **Evals** tab alongside `ProviderHealthTracker` EWMA latencies.

---

## 8. Target KPIs: Current vs. Phase 1 vs. Phase 3

| Metric | PARADOX v2 (Now) | Target: Phase 1–2 (BYOK + Native) | Target: Phase 3 (+FlashCUA GPU) |
| :--- | :--- | :--- | :--- |
| Capture latency | ~40–100 ms (Python/PIL) | **<15 ms** (MSS/X11) / **<6 ms** (Rust) | **<6 ms** |
| Action output tokens | ~40–120 (JSON plan) | **<10 tokens** (PARADOX-RIL) | **<10 tokens** (RIL) |
| Closed-loop click turn | ~2,000–10,000 ms | **~450–900 ms** (Gemini Live / Groq) | **~100–220 ms** |
| Aim Trainer (ms/target) | Not measured yet | **<1,200 ms** | **~220–350 ms** |
| Barge-in / stop latency | Manual Stop button | **<150 ms** (VAD + `Esc×2`) | **<150 ms** |
| Frame skip / byte savings | 80% / 92% (synth eval) | **>90–98%** (live desktop) | **>95–98%** (H.265 tiles) |
| Step ratio vs human | Not measured | **≤1.5×** | **≤1.3×** |
| Host RAM (RSS) | **~132 MB** | **<250 MB** | **<250 MB** (+ remote GPU) |
| Live benchmark suite | 52/52 deterministic | + Aim Trainer + 15 OSWorld-style live tasks | + Skydive-Arena & ScreenSpot-Pro subset |

---

## Appendix A: Disambiguation Note — `skydive-project/skydive`

There is also an unrelated open-source project named **Skydive** (`github.com/skydive-project/skydive`) — a **Go-based real-time network topology and packet flow analyzer** using distributed Agents (Netlink, OVSDB, Docker, Libvirt, AF_PACKET/eBPF/PCAP) streaming mutations over WebSockets/RPC to a central Analyzer (Etcd + Elasticsearch + Gremlin query language + Grafana/Web UI). Its *agent-aggregator real-time graph streaming pattern* is conceptually similar to streaming OS accessibility/window trees, though it is **not** an AI computer-use agent.

---

## Appendix B: Key Sources & References

- **FlashCUA Repo:** https://github.com/Pranjal2041/FlashCUA
- **FlashCUA Technical Blog (CMU L3 Lab):** https://cmu-l3.github.io/blog/2026/flashcua/
- **OpenAI Skydive:** https://openai.com/ (Skydive desktop real-time voice/video CUA & WebRTC relay+transceiver engineering notes)
- **Skydive-Neo:** `arXiv:2612.36607` — *An Open-Source Native Full-Duplex Voice Computer-Use Agent*
- **MiniSkydive & Skydive-Arena:** `arXiv:2612.35593` — *Exploring Open-Source Full-Duplex Agents for Real-Time Computer Use and Interaction*
- **OSWorld-Human:** `arXiv:2506.16042` — *Benchmarking the Efficiency of Computer-Use Agents* (WES & step efficiency)
- **ScreenSpot-Pro:** `arXiv:2504.07981` — *GUI Grounding for Professional High-Resolution Computer Use*
- **Agent S2:** `arXiv:2504.00906` — *A Compositional Generalist-Specialist Framework for Computer Use Agents*
- **UI-TARS / UI-TARS-2:** `arXiv:2501.12326` / `arXiv:2509.02544`
- **OmniInteract:** `arXiv:2605.26485` — *Benchmarking Real-World Streaming Interaction for Real-Time Omnimodal Assistants*
- **Open-Source Skydive Alternatives:** `Valen-Team/open-skydive`, `saadkamal/opensky`, `lymvista/DeskDive`, `web-casa/divemakeup`, `starixs/StarDive`, `FangKuaiAAA/DSDiveX`
- **PARADOX v2 Design Doc:** [SYSTEM_DESIGN_V2.md](file:///data/workspace/Logith_P/projects/paradox/docs/SYSTEM_DESIGN_V2.md)

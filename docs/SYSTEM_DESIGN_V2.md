# PARADOX v2 — System Design & Architecture Specification

This specification documents the full-stack audit of PARADOX, the target modular architecture, efficiency algorithms adapted from OpenAI Skydive and Skydive-Neo, the upgraded multi-agent DAG orchestrator, the zero-AI-slop UI redesign, and the automated evaluation framework.

---

## 1. Audit Findings (Verified Baseline)

Running static checks (`ruff`), AST inspection, security grep, and `.venv/bin/pytest -q` (114/115 passing, 1 failing) uncovered:

### Confirmed Runtime Bugs
1. **Silent `NameError` in multi-turn agent loop** (`paradox/memory/context.py:803`): passes undefined `use_reasoning` instead of `use_smart`; swallowed by `except Exception: pass`, killing follow-up reasoning on every streamed tool observation turn.
2. **Silent `NameError` in WhatsApp 5-minute monitor** (`paradox/server/app.py:312, 336-339`): calls `time.time()` and `subprocess.Popen` without importing `time` or `subprocess`.
3. **Late-binding exception closure** (`paradox/desktop/floating_orb.py:244`): `lambda: ... str(exc)` runs on the Qt main loop after Python clears `exc`.
4. **Loop-variable closure (`B023`)** (`paradox/desktop/floating_orb.py:449`, `paradox/desktop/tray_applet.py:963`): `_recv_exact` closes over loop variable `sock`.
5. **Triplicated method (`F811`)** (`paradox/memory/store.py:200, 358, 427`): `search_memories` defined three times inside `MemoryStore`.
6. **Dropped DAG metadata** (`paradox/planner/engine.py:_normalize_single_step`): silently discards `id`, `depends_on`, and `reason` emitted by the planner LLM.
7. **Broken isolated worktree handoff** (`paradox/tools/agent_tools.py:_cleanup_worktree`): deletes branch and temp directory before returning edits; callers receive only `diff_stat`, never the actual unified patch or modified file paths.
8. **Missing `matplotlib` fallback** (`paradox/research/visual_gen.py`): `render_data_chart` returns `None` when `matplotlib` is absent (the single failing test in the 115-test baseline).
9. **Hardcoded port `8765`** in `paradox/server/app.py` for LAN QR, tray dock, and circle overlay instead of deriving from `PARADOX_PORT` / request URL.

### Security & Hygiene Issues
- **15+ `innerHTML` XSS sinks** in `paradox/server/static/app.js` (including external WhatsApp contact names/previews, audit summaries, memory keys/values, and window titles).
- **100 `try ... except Exception: pass` blocks** masking real failures.
- **Unused imports & dead variables** (`visual_audit.py`, `web_builder.py`, `cli_anything_tools.py`, `file_tools.py`, `power_tools.py`, `system_tools.py`, `vision_tools.py`).

### Structural & UI/UX Debt
- God files: `paradox/server/app.py` (1,230 LOC), `paradox/server/static/app.js` (3,057 LOC), `paradox/server/static/styles.css` (1,565 LOC).
- UI/UX AI slop: scanline overlay, radial caustic blobs, grid background, fake sci-fi copy (`NEURAL INTERFACE STANDBY`, `AUDIO BUS //`, `NEURAL TRANSCRIPT`, `POWER CELL`, `NEURAL ENGINE`, `PHASE 8 · LINUX`), all-caps chrome labels, emoji-cluttered dropdowns.
- No live multi-agent DAG visualization, no mid-task steering/interruption UI, no frame-delta streaming telemetry, no automated evaluation suite.

---

## 2. OpenAI Skydive & Skydive-Neo Efficiency Mapping

OpenAI **Skydive** replaces turn-based screenshot-polling computer-use loops (`capture -> upload -> wait -> click -> wait`) with continuous audio-visual streaming, native interruption, and closed-loop visual feedback. **Skydive-Neo** extends this with single-spine 128K causal interleaving, **distant screenshot folding**, and post-hoc **Multi-Token Prediction (MTP)** for sub-second reflexes.

Because PARADOX runs across external/BYOK LLM providers rather than custom weights, we adopt the **systems-level algorithms** that deliver near-Skydive efficiency within provider boundaries:

| Skydive / Skydive-Neo Mechanism | PARADOX v2 Module | Concrete Algorithm & Measurable Win |
| :--- | :--- | :--- |
| Continuous frame stream instead of full-PNG polling | `paradox/vision/frame_delta.py` (`FrameDeltaStream`) | 8x8 grayscale perceptual difference hash + 16x16 grid tile diffing; skips identical frames, emits changed-region ROI bounding box & delta ratio, waits for visual settle instead of fixed `sleep()`. Cuts redundant vision uploads/tokens 5x–20x on static or localized updates. |
| Distant screenshot/observation folding | `paradox/memory/folding.py` (`ContextFolder`) | Single-spine budget manager: retains the latest N turns/observations verbatim and folds older tool outputs/screenshots into structured compact digests with explicit token estimation and pinning. Cuts prompt bloat and mitigates lost-in-middle degradation. |
| Zero-stall provider routing & MTP-like low-TTFT | `paradox/ai/circuit_breaker.py` (`ProviderHealthTracker`) | Per-`(provider, model)` EWMA latency tracker + sliding failure counter + exponential cooldown circuit breaker on 429/5xx/timeouts. Automatically promotes fastest healthy configured provider so dead/rate-limited models cost 0ms on subsequent turns. |
| Full-duplex mid-task steering & interruption | `paradox/orchestrator/engine.py` + `paradox/server/routers/orchestrator.py` | Cooperative `SteeringChannel` (`asyncio.Event` + queued user directive) attached to active runs; users can inject course-corrections or cancel mid-execution via API/WS without restarting the session. |
| Closed-loop verification | `TaskPlanner` + `FrameDeltaStream.wait_for_change` | Tracks action fingerprints to stop infinite identical retries; verifies visual/file end-state changed before declaring completion. |

---

## 3. Target Module Architecture (Deep Modules, Clean Seams)

Following `codebase-design` principles, each new capability exposes a small interface over deep implementation logic:

```text
paradox/
  ai/
    circuit_breaker.py    # ProviderHealthTracker: EWMA latency + circuit breaker seam
    router.py             # Health-aware ordering, budget stats, structured fallback
  memory/
    folding.py            # ContextFolder: distant observation folding + token budget
    store.py              # Deduplicated SQLite WAL store (single search_memories)
  vision/
    frame_delta.py        # FrameDeltaStream: tile diff, ROI crop, visual settle check
  orchestrator/
    __init__.py
    engine.py             # MultiAgentOrchestrator: DAG wave scheduler, context isolation,
                          # blackboard artifact store, forward_message, stall detector,
                          # budget guard, adversarial verifier, worktree patch capture
  server/
    app.py                # Slimmed app wiring + fixed imports + dynamic port helper
    routers/
      __init__.py
      orchestrator.py     # /api/orchestrator/{run,runs,steer,cancel}
      vision_stream.py    # /api/vision/frame-delta, /api/vision/stream-stats
      evals.py            # /api/evals/latest, /api/evals/run
    static/
      index.html          # Clean precision-instrument workbench layout (zero AI slop)
      styles.css          # Restrained graphite/obsidian design system, accessible contrast
      app.js              # XSS-safe DOM builder, modular UI controllers, live DAG & delta HUD
  tools/
    agent_tools.py        # Thin tool adapter over MultiAgentOrchestrator
    phone_tools.py        # Enhanced ADB diagnostics helper
    blender_tools.py      # Health/status check tool for Blender binary & live add-on
  research/
    visual_gen.py         # Matplotlib + pure-Pillow high-DPI fallback chart renderer
evals/
  __init__.py
  dataset.py              # 52 stratified cases (simple, medium, complex, very_complex)
  metrics.py              # Multi-dimensional rubric, AI-slop detector, XSS static check
  run_evals.py            # CLI benchmark runner + JSON report generator
```

### Multi-Agent Orchestrator v2 Invariants
1. **Context Isolation by Default**: Workers receive only their subtask instruction plus explicit referenced blackboard keys (`inputs`), never the parent's full transcript.
2. **DAG Waves with Bounded Concurrency**: Topological wave sorting via Kahn's algorithm with explicit cycle detection and `asyncio.Semaphore(max_concurrency)`.
3. **Anti-Telephone-Game Handoff**: `forward_message(content, direct=True)` lets a specialist deliver final verified output verbatim without lossy supervisor paraphrasing.
4. **Blackboard Artifact Store**: Typed in-memory + optional JSON-persisted key/value store shared across waves so downstream workers read exact upstream outputs.
5. **Stall & Budget Guards**: Enforces `max_steps_per_worker`, `max_total_tool_calls`, `max_wall_time_sec`, and identical-tool-call repetition detection.
6. **Worktree Patch Capture**: For `workspace="branch"`, captures `git diff` patch text and changed files list *before* cleaning up the temporary worktree.
7. **Live Event Stream**: Emits structured `orchestrator_event` payloads (`run_started`, `wave_started`, `worker_started`, `worker_tool`, `worker_done`, `worker_failed`, `verifier_done`, `run_done`) over WebSocket for live HUD rendering.
8. **Optional Adversarial Verifier**: When `verify=True`, runs an independent critique pass checking for unsupported claims, missing requirements, and contradictions before returning synthesis.

---

## 4. UI/UX Redesign Principles (Zero AI Slop)

- **Subject**: Personal Linux desktop assistant & multi-agent workbench.
- **Palette** (quiet graphite foundation, one signal accent reserved for live state):
  - Canvas: `#0D1117`
  - Surface: `#141922`
  - Elevated: `#1B222E`
  - Border: `rgba(255, 255, 255, 0.08)`
  - Text primary / muted: `#EDF2F7` / `#8B98A9`
  - Active signal accent: `#3B82F6` (blue), `#22C55E` (ready), `#EF4444` (stop/error), `#F59E0B` (awaiting approval)
- **Typography**: Clean system sans (`Inter`, system-ui) with `JetBrains Mono` strictly for code, logs, and tabular numbers. Sentence-case labels, no tracked-out all-caps eyebrows, no decorative scanlines/caustics/grids.
- **Copy**: Plain, direct labels — *System*, *Activity*, *Models*, *Voice*, *Memory*, *Tools*, *Agents*, *Screen share*, *Stop*.
- **Security**: All dynamic DOM content rendered via `textContent` / safe element builder `el()`; zero untrusted `innerHTML` interpolation.
- **Accessibility & Motion**: Visible `:focus-visible` outlines, `prefers-reduced-motion: reduce` support, clean responsive breakpoints down to mobile.
- **New Workbench Capabilities**: Live **Agents** drawer (shows DAG waves, worker status, tool counts, elapsed ms, and steering input), **Frame-Delta** badge showing skip ratio & token savings during screen share, and **Pending approval** banner with clear Approve / Cancel actions.

---

## 5. Verification & Quality Gates

1. `ruff check paradox evals --select F821,F822,F823,E9,B023,F811,F401,F841` -> 0 errors.
2. `.venv/bin/pytest -q` -> all existing 115 tests + new v2 unit/integration tests pass.
3. `.venv/bin/python -m evals.run_evals` -> deterministic rubric, stratified accuracy, Skydive frame-delta reduction, context-folding compression, DAG parallel speedup, AI-slop gate, and XSS static audit all green.
4. Docker image rebuilt cleanly and `paradox-cloud` healthy on `127.0.0.1:8787`.

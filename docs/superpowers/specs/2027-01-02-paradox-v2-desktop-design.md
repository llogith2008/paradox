# PARADOX v2 Desktop Upgrade — Design Specification

**Date:** 2027-01-02  
**Status:** Draft for User Review (Self-Reviewed — Zero TBDs)  
**Baseline Commit:** `372376e` (`origin/main`)  
**Methodology:** Spec-Driven Development (SDD) — Approach A (Layered In-Place Upgrade)

---

## 1. Shared Understanding, Goals & Strict Scope Freeze

PARADOX v2 upgrades the native Rust desktop companion (`desktop-rust/`) into a standalone, zero-friction, conversational Windows + Linux desktop assistant styled after PARADOX v1 (*Fluid Graphite Workspace*, [styles.css](../../../paradox/server/static/styles.css) & [index.html](../../../paradox/server/static/index.html)), without introducing any new Rust crate dependencies.

### In-Scope Features (Strict Freeze — Exactly These 10 Features)
1. **Natural Tamil & English conversation + 100% offline voiceover** (no literal reading of file paths, IP addresses, URLs, JSON, code blocks, lists, or stack traces).
2. **PARADOX v1 *Fluid Graphite* UI theme** ported into native `egui` with all 7 switchable accent themes and zero AI-slop cards/badges.
3. **Playwright CLI UI & alignment verification** via a matching static HTML/CSS/JS spec mirror harness (`tools/ui-preview/`), paired with native live Win32 capture/UIA verification.
4. **Chat-only conversation feed** strictly separated from technical diagnostics (`STEP`, `RPC`, `DELTA`, `WIN`, `(fast=... · expert=...)` never appear in chat or mini-chat).
5. **Compact floating companion bar** redesigning the bottom-right orb popover into a sleek mini voice+chatbox (clean conversation bubbles only, live voice indicator, Stop, Deck toggle).
6. **Rectified Model Config & zero Vault Unlock UX** in the Deck — OS-bound encrypted storage (Windows DPAPI / Linux `0600` key) auto-loading on launch with zero passphrase prompt.
7. **No terminal window on Windows launch** (`#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]`) while keeping `--self-test` CLI checks working cleanly.
8. **Always-on hands-free voice with smart conversational gating** (ON by default, 20-second active conversation window, wake name `"Paradox"` / `"பாரடாக்ஸ்"`, side-talk silently dropped, mic paused while TTS speaks).
9. **Autonomous ToolForge (write + verify + execute + reuse)** within safe sandbox capabilities (`FsRead`, `FsWrite`, `Clock`, `Process`, `Env` — no `Net`, hard-blocks preserved).
10. **Cross-session memory, prior-chat analysis & self-improvement loop** (append-only redacted archive, failure/correction distiller, capped editable `learned_hints`, language/tone preference tracking).

### Locked Architectural Decisions
- **Decision #1 (UI & Playwright):** Keep native `eframe`/`egui` desktop app + build `tools/ui-preview/` HTML/CSS/JS mirror tested by Playwright CLI + verify native app via Win32 screenshot/UIA.
- **Decision #2 (Model Secret Storage):** OS-bound encrypted storage with zero passphrase prompt (Windows DPAPI `CurrentUser` scope; Linux `0600` device-bound key with optional `secret-tool`).
- **Decision #3 (TTS Strategy):** **100% offline only** — keep legacy `rhasspy/piper` `2023.11.14-2` (MIT) for English (`en_US-lessac-medium.onnx`) AND bundle **`OHF-Voice/piper1-gpl`** (`piper-tts` PyPI package, **GPL-3.0-or-later**) as an isolated sidecar CLI (`piper-ta/piper-ta(.exe)`) for Tamil (`ta_IN-google-medium.onnx`).
- **Decision #4 (Hands-Free Gating):** Smart conversational gating (`always_on_mic: true` default, wake word OR direct command/follow-up inside 20s window, side-talk silently ignored, TTS echo guard).
- **Decision #5 (Autonomous ToolForge Boundary):** Auto-create, smoke-test, execute immediately, and reuse saved tools inside `{FsRead, FsWrite, Clock, Process, Env}` (no `Net`), under `CommandPolicy` hard-blocks and hard timeouts (`15_000 ms` default, `60_000 ms` max).

### Hard Guardrails & Non-Goals
- **No `desktop-rust/Cargo.toml` or `desktop-rust/Cargo.lock` modifications** (CI enforces `cargo test --workspace --locked`).
- **No unrelated refactors** outside the 10 features above (e.g., no changes to `pnp/1` crypto protocol, cloud server auth, `skydive.rs` coordinate math, or mobile pairing).
- **No secrets committed or logged** (`.env`, `.env2`, `intabox.txt`, API keys, bearer tokens).
- **Single consolidated CI build:** Batch all code, unit tests, and Playwright checks locally; push **one** commit batch to trigger `.github/workflows/build-desktop-rust.yml` only after everything passes locally.

---

## 2. Module Boundaries & File Map (De-Monolith Guardrail)

New logic **must not** be piled into `app.rs` (3,126 lines) or `worker.rs` (2,598 lines). Those files shrink into thin wiring shells delegating to focused, unit-testable modules:

```text
desktop-rust/crates/paradox-node/src/agent/
├── mod.rs                # Thin orchestrator wiring modules below (re-exports public types)
├── conversational.rs     # NEW: Language/tone tracker, speech-friendly scrubber, (chat_reply, spoken_text, tech_detail)
├── voice_gate.rs         # NEW: Smart hands-free utterance gate (stop, wake word, command/follow-up, 20s window)
├── os_secret.rs          # NEW: Zero-prompt OS-bound encrypted storage (Win DPAPI / Linux 0600+keyring) + migration
├── self_improve.rs       # NEW: chat_archive.jsonl writer, preference/alias distiller, capped learned_hints
├── model_vault.rs        # UPDATE: Add normalize_model_id(), provider rectification, OsSecret persistence shim
├── vlm_client.rs         # UPDATE: Apply normalize_model_id() on request build; verify reasoning_effort="none"
├── voice.rs              # UPDATE: Route TA Unicode/hint -> piper-ta sidecar, EN -> piper 1.2, strict UTF-8 stdin
├── forge/mod.rs          # UPDATE: Compact catalog_summary() + auto_forge_and_run helper
├── host_router.rs        # UPDATE: Recognize reusable forged tools & AutoForgeAndRun triggers
└── memory.rs             # UPDATE: Add archive/self-improvement hooks without breaking existing MemoryStore tests

desktop-rust/crates/paradox-ui/src/
├── main.rs               # UPDATE: #![cfg_attr(target_os = "windows", windows_subsystem = "windows")] + AttachConsole for --self-test
├── theme.rs              # UPDATE: Full V1 Fluid Graphite tokens + 7 switchable ThemeId palettes + persisted UI prefs
├── state.rs              # NEW: ParadoxAppState, ChatMessage vs DiagEvent separation, UiPrefs
├── views/
│   ├── mod.rs            # NEW: View module exports
│   ├── deck.rs           # NEW: V1 topbar, collapsible sidebar, activity strip, chat-only feed, Focus timer
│   ├── orb.rs            # NEW: Bottom-right orb + compact voice+chatbox companion (zero Step traces)
│   ├── models.rs         # NEW: Zero-passphrase Models tab (auto-loaded, legacy import, endpoint tester)
│   ├── forge.rs          # NEW: ToolForge catalog, capability badges, run/delete, auto-forge indicator
│   ├── memory.rs         # NEW: Saved facts, distilled preferences, learned_hints (edit/delete), archive stats
│   ├── settings.rs       # NEW: Command policy, Diagnostics drawer, Devices, Security, optional Remote VM plugin
│   └── modals.rs         # NEW: Local command & remote approval modals
├── app.rs                # SHRINK: eframe::App shell delegating layout to views/* (< 500 lines target)
├── worker_voice.rs       # NEW: Hands-free VAD loop, VoiceGate integration, echo guard, offline TTS dispatch
└── worker.rs             # SHRINK: Tokio command/control loop delegating voice & auto-load to worker_voice.rs

scripts/
├── bundle_offline_voice.py  # UPDATE: Add piper-ta (piper1-gpl) build + ta_IN-google-medium + real EN & TA WAV smoke test
└── build_piper_ta.py        # NEW: Minimal stdin->WAV wrapper packaged via PyInstaller --onedir

tools/ui-preview/
├── index.html            # NEW: Exact V1 Fluid Graphite spec mirror (Deck, 7 themes, Diagnostics, Orb, Models, Memory)
├── styles.css            # NEW: Mirror of theme.rs V1 design tokens
├── app.js                # NEW: Interactive state switcher for Playwright audits (no external CDN deps)
└── verify_ui.mjs         # NEW: Automated Playwright CLI audit script (layout, overflow, contrast, alignment)
```

---

## 3. Feature Specifications & Interfaces

### 3.1 Standalone Windows Launch & CLI `--self-test` (`main.rs`)
- Add `#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]` at the top of `desktop-rust/crates/paradox-ui/src/main.rs`.
- On Windows, when `--self-test` is present in `std::env::args()`, call `AttachConsole(ATTACH_PARENT_PROCESS)` (`0xFFFF_FFFF`) via a minimal `#[link(name = "kernel32")] extern "system"` declaration (since `windows-sys` does not enable `Win32_System_Console`, preserving zero `Cargo.toml`/`Cargo.lock` edits) before writing stdout/stderr (ignoring error when launched without a parent console). Additionally, write the self-test summary line to `%APPDATA%\paradox\logs\self-test.last.txt` (or `$XDG_DATA_HOME/paradox/logs/self-test.last.txt` on Linux) so automated checks work reliably both with and without an attached console.
- Exit code remains `0` on pass, `1` on fail.
- All `std::process::Command` spawns on Windows continue setting `CREATE_NO_WINDOW` (`0x0800_0000`) and explicit UTF-8 input/output decoding (`from_utf8_lossy`).

### 3.2 Zero-Friction OS-Bound Model Config & Provider Rectification (`os_secret.rs`, `model_vault.rs`, `vlm_client.rs`)
- **Primary storage path:** `<paradox_dir>/models.osenc.json` containing `{"scheme":"win_dpapi"|"linux_local_v1","version":1,"ciphertext_b64":"..."}`.
  - **Windows (`scheme: "win_dpapi"`):** Calls PowerShell `[Console]::InputEncoding = [System.Text.Encoding]::UTF8; [Console]::OutputEncoding = [System.Text.Encoding]::UTF8` with `System.Security.Cryptography.ProtectedData::Protect/Unprotect(..., $null, [DataProtectionScope]::CurrentUser)` — bytes passed strictly via UTF-8 stdin/stdout (`CREATE_NO_WINDOW`), zero secrets in CLI args or env vars.
  - **Linux (`scheme: "linux_local_v1"`):** Encrypts JSON using existing `paradox_crypto::EncryptedVault` (Argon2id + ChaCha20-Poly1305) with a 32-byte random key retrieved from `secret-tool lookup service paradox account models-key` when available, falling back to `<paradox_dir>/models.local.key` (`0600` permissions, verified on load).
- **Zero-prompt startup flow:**
  1. `worker.rs` calls `os_secret::load_default_models()` during initialization.
  2. If found and valid, initializes `TwoBrainRouter` + `LocalAgent`, flips `control_shared.vault_unlocked = true`, and emits `UiEvent::ModelsReady(cfg)` immediately — zero passphrase dialog anywhere.
  3. On `Save`, `models.rs` validates URLs (`https://` or loopback `http://`, no embedded creds), rectifies model IDs, saves via `os_secret::save_default_models(&cfg)`, and hot-reloads `LocalAgent` immediately preserving `MemoryStore`, `TraceLogger`, and `CommandPolicy`.
  4. **One-time migration helpers (inside `Models` tab only):**
     - *"Import legacy encrypted vault"* (`models.vault.json` — optional passphrase prompt strictly inside that modal action, then converts to `models.osenc.json`).
     - *"Import from `.env`"* (explicit user file picker/path, parses `MODAL_BASE_URL`, `MODAL_MODEL`, `MODAL_API_KEY`, `MODAL_KEY`, `MODAL_SECRET`, `GEMINI_API_KEY`, `OPENAI_API_KEY`).
- **Model ID Normalization (`normalize_model_id`):**
  - Applied on both save and `HttpVlmClient` request serialization:
    - `qwen4-35b-a3b` / `qwen/qwen4-35b-a3b` (case-insensitive) → `Qwen/Qwen4-35B-A3B`
    - Trims whitespace and leading `models/` for Gemini REST endpoints.
  - `ProviderKind::ModalQwen` enforces `"reasoning_effort": "none"` on chat and vision payloads so thinking tokens never leak into replies.
- **Error Handling:** Corrupt/unreadable `models.osenc.json` never crashes launch and never overwrites the existing file; emits a concise `DiagEvent` and displays a single clean inline prompt in the `Models` tab.

### 3.3 Natural Tamil & English Conversation + 100% Offline TTS (`conversational.rs`, `voice.rs`, `scripts/build_piper_ta.py`, `scripts/bundle_offline_voice.py`)
- **Conversational Output Contract (`conversational.rs`):**
  ```rust
  pub struct ConversationalReply {
      pub chat_text: String,     // Natural, concise, human reply shown in Chat & Orb
      pub spoken_text: String,   // Speech-safe plain text fed to TTS (no paths/IPs/JSON/lists/errors)
      pub tech_detail: String,   // Preserved strictly in DiagEvent + trace JSONL
      pub language: ReplyLang,   // En | Ta | Tanglish
  }
  ```
- **Tone & Language Detection:**
  - `ReplyLang::detect(user_text)`: Tamil Unicode (`U+0B80..=U+0BFF`) → `Ta`; common romanized Tamil cues (`epdi`, `irukka`, `pannu`, `pattu`, `paatu`, `sollu`, `nanba`, `da`, `machi`, `enna`, `illa`, `podu`, `va`, `po`, `thambi`, `bro`) → `Tanglish`; otherwise `En` (overridable via sidebar `Language: Auto / EN / TA`).
  - `ToneMode`: `Friend` (default), `Concise`, `Professional`, `Coach` — persisted in `ui_prefs.json`.
- **Deterministic Speech Scrubber (`to_spoken_text`, pure-Rust scanner — zero `regex` crate dependency):**
  1. Strips code fences (`` ```...``` `` → omitted or replaced with *"I ran that check"*).
  2. Replaces Windows/Linux paths (`[A-Za-z]:\[^\s'"`)]+` or `/(?:home|usr|etc|var|tmp)/[^\s'"`)]+`) with friendly nouns (`"your wallpaper folder"`, `"that file"`, `"that app"`).
  3. Replaces URLs with domain name or omits them; replaces IPv4 addresses (e.g., `192.168.1.4`) inside prose with *"your local network address"* unless the user explicitly asked *"what is my IP"*.
  4. Replaces JSON objects, `(fast=X · expert=Y)`, `exit=0`, `ms` timings, `WMI`, `UIA`, `shell:AppsFolder`, and stack traces with natural phrasing.
  5. Collapses multi-line lists (> 2 items) into conversational summaries (*"I found 6 items, starting with Notepad and Paint."*).
  6. Converts error strings (`Could not ...`, `HTTP 5xx`, `timed out`) into calm conversational sentences with a helpful next step in the active language (`En`, `Ta`, or `Tanglish`).
  7. Caps spoken output to `<= 320` chars on natural sentence boundaries (`.` / `?` / `!` / `।`), never mid-word.
- **Exact Offline Tamil + English TTS Architecture (Zero TBDs):**
  - **English (`en_US-lessac-medium.onnx`):** Legacy standalone **`rhasspy/piper` `2023.11.14-2`** (MIT license) at `<bundle>/piper/piper(.exe)` + `<bundle>/models/tts/en_US-lessac-medium.onnx` (+ `.onnx.json`). Fast, small, zero Python dependency.
  - **Tamil (`ta_IN-google-medium.onnx`):** **`OHF-Voice/piper1-gpl`** (`piper-tts` PyPI package, **GPL-3.0-or-later**) frozen as an **isolated subprocess sidecar** at `<bundle>/piper-ta/piper-ta(.exe)` using PyInstaller `--onedir --collect-all piper` inside `scripts/bundle_offline_voice.py`:
    - Wrapper script `scripts/build_piper_ta.py`: reads UTF-8 text from `sys.stdin.buffer`, invokes `piper.PiperVoice.load(model_path)` and `voice.synthesize_wav(text, wave_file)` (using `espeak-ng` bundled inside the PyInstaller directory), writes 16-bit PCM WAV to `--output-file`, exits `0`.
    - Voice files downloaded from `https://huggingface.co/rhasspy/piper-voices/resolve/main/ta/ta_IN/google/medium/ta_IN-google-medium.onnx` and `.onnx.json` into `<bundle>/models/tts/`.
    - **License Compliance Boundary:** `piper-ta` executes strictly as a separate OS process communicating via stdin + temporary WAV file (never linked into `paradox-node` or `paradox-ui`). Bundle includes `piper-ta/LICENSE-GPL-3.0.txt` and `THIRD_PARTY_NOTICES.md` noting `piper-tts` / `espeak-ng` GPL-3.0-or-later terms and corresponding source repository (`https://github.com/OHF-Voice/piper1-gpl`).
    - **Why `sherpa-onnx` was NOT chosen as primary:** `k2-fsa/sherpa-onnx` (Apache-2.0) has no stock official `vits-piper-ta_IN` release in its model zoo; its Indic alternative (`MatiasLin/sherpa-onnx-vits-rasa-13`) requires a custom PR `#3849` build/exporter and carries a much larger 13-language multi-speaker graph. It remains documented only as a future Apache-2.0 swap path if GPL sidecar distribution is ever unacceptable.
  - **Exact CI Build Steps (`scripts/bundle_offline_voice.py` + add `scripts/build_piper_ta.py` to `.github/workflows/build-desktop-rust.yml` `paths:`):**
    1. `python -m pip install --upgrade "piper-tts>=1.3.0" pyinstaller` (Windows & Linux matrix runners in `.github/workflows/build-desktop-rust.yml`).
    2. Run `pyinstaller --noconfirm --onedir --name piper-ta --collect-all piper --console scripts/build_piper_ta.py` → copy `dist/piper-ta/` to `<bundle>/piper-ta/`.
    3. Download `ta_IN-google-medium.onnx` + `.onnx.json` into `<bundle>/models/tts/`.
    4. Copy `THIRD_PARTY_NOTICES.md` + GPL-3.0 license text into `<bundle>/piper-ta/`.
    5. **CI Smoke Tests (fail-closed — build fails if either fails):**
       - English: run `piper(.exe)` on `"Paradox offline English voice is ready."` → verify WAV exists, size `>= 10_000` bytes, RMS amplitude `> 0.005`.
       - Tamil: run `piper-ta(.exe)` on `"வணக்கம், நான் பாரடாக்ஸ். உங்கள் உதவிக்கு தயாராக இருக்கிறேன்."` → verify WAV exists, size `>= 10_000` bytes, RMS amplitude `> 0.005`.
  - **Runtime Routing & Fallback Order (`voice.rs`):**
    - If `contains_tamil_script(text)` or `lang_hint` starts with `"ta"`:
      1. `<exe_dir>/piper-ta/piper-ta(.exe)` + `models/tts/ta_IN-google-medium.onnx`
      2. OS speech (`System.Speech` on Windows / `spd-say` or `espeak-ng` on Linux) — dev builds only
      3. If Tamil voice missing AND OS speech lacks Tamil voice: speak `english_fallback` summary via Piper EN (never silence or garbled bytes).
    - Otherwise (English / Tanglish):
      1. `<exe_dir>/piper/piper(.exe)` + `models/tts/en_US-lessac-medium.onnx`
      2. OS speech — dev builds only.
  - Note: Tanglish replies sent to TTS prefer crisp spoken English phrasing for Latinized Tamil terms or true Tamil script via `piper-ta` when `ReplyLang == Ta`, preventing awkward English-accented phonetics on long Tamil words.

### 3.4 V1 *Fluid Graphite* Theme, Chat-Only Separation & Compact Floating Bar (`theme.rs`, `state.rs`, `views/*`, `tools/ui-preview/`)
- **7 Exact V1 Theme Palettes (`ThemeId` in `theme.rs`, persisted in `ui_prefs.json`):**
  - `Graphite` (default): `bg #0c0f14`, `surface #141820`, `elevated #1c222d`, `accent #3b82f6`
  - `Midnight`: `bg #0d0b15`, `surface #151224`, `elevated #1e1a33`, `accent #9d8cff`
  - `Emerald`: `bg #0a1210`, `surface #101d19`, `elevated #172923`, `accent #30d158`
  - `Amber`: `bg #120e09`, `surface #1c160e`, `elevated #271f14`, `accent #ff9f0a`
  - `Crimson`: `bg #130b0e`, `surface #1e1216`, `elevated #29181e`, `accent #ff453a`
  - `Slate`: `bg #0b1117`, `surface #121b25`, `elevated #1a2533`, `accent #5ac8fa`
  - `Frost` (light): `bg #f4f5f7`, `surface #ffffff`, `elevated #eceef2`, `text #111827`, `accent #007aff`
- **Strict Chat vs Diagnostics Separation (`state.rs`):**
  - `chat_messages: VecDeque<ChatMessage>` (`role: User | Assistant`, `text: String`, `language: ReplyLang`, `timestamp: String`) — **ONLY** natural human conversation. Zero `STEP`, `RPC`, `DELTA`, `WIN`, `INFO`, `(fast=...)`, or raw stack traces.
  - `diag_events: VecDeque<DiagEvent>` (`level`, `tag`, `text`, `ts`) — shown ONLY inside `Settings → Diagnostics` drawer (plus `Open Logs` button).
  - `activity_caption: String` — one short human status line in the top activity strip (`"Ready"`, `"Listening..."`, `"Opening Paint..."`, `"Working on your request..."`), never raw coordinates or JSON.
- **Deck Layout (`views/deck.rs`):**
  - **Topbar (48px):** Accent dot + `Paradox` + `Local workspace` / active status pill, right-aligned `Share screen`, `More` menu (`Diagnostics`, `Logs`), `Float` button, `Stop` button.
  - **Collapsible Sidebar (256px, toggles cleanly for narrow/wide mode):**
    - `System`: LED grid (`Listening`, `Thinking`, `Speaking`, `Screen`) + compact CPU/RAM/Disk/Battery bars (from cached background probe, refreshed every 10s without blocking UI).
    - `Model`: Active Fast/Expert model names, `Tone` dropdown (`Friend`, `Concise`, `Professional`, `Coach`), 7 `Theme` color swatches.
    - `Stream`: `Frames`, `Skipped`, `Saved %`.
    - `Voice`: `Hands-free voice` toggle (**ON** by default), `Spoken replies` toggle (**ON** by default), `Language` dropdown (`Auto / Tanglish`, `English`, `Tamil`).
    - `Focus timer`: `25:00` countdown with `Start / Reset`.
  - **Main Pane:**
    - `Activity Strip`: 38px animated core orb + concise state title + caption + message filter input.
    - `Segmented Tabs` (sliding spring pill): `Chat`, `Models`, `Forge`, `Memory`, `Settings`.
    - `Chat`: Clean user/assistant message bubbles, empty-state starter chips (English + Tanglish), bottom composer (`Message Paradox...`, `Send`, compact voice state indicator/mute button — no mandatory "Click to listen" workflow).
    - No `Unlock Models` banner in the Deck.
- **Compact Floating Companion Bar (`views/orb.rs`):**
  - Collapsed: `88×88` glowing bottom-right aurora orb (drag to move, click to expand, right-click for Deck, excluded from screenshots via `WDA_EXCLUDEFROMCAPTURE`).
  - Expanded: `380×300` (min `320×220`, max `440×400`) frosted rounded chatbox with:
    - Slim header: mini orb + `Paradox` + live voice dot + `Deck` + collapse (`●`).
    - Scrollable **chat-only** message bubbles (zero `Step:` lines, zero error dumps).
    - Compact bottom bar: `Message Paradox...` + `Send` + hands-free mute/listen pill (`Listening` / `Thinking` / `Speaking` / `Muted`) + `Stop`.
- **Playwright CLI Spec Mirror (`tools/ui-preview/`):**
  - Mirrors exact V1 colors, spacing, typography, 7 themes, Deck (expanded + collapsed sidebar), Models (zero passphrase), Forge, Memory, Diagnostics drawer, and Floating Orb (collapsed + expanded).
  - `tools/ui-preview/verify_ui.mjs` drives Playwright CLI across viewports `1280×720`, `980×680`, `720×520`, and `380×300` in all 7 themes (including `Frost` light mode) and asserts:
    - Zero horizontal overflow (`scrollWidth <= clientWidth`).
    - Zero clipped/overlapping header, sidebar, composer, or floating bar buttons (`getBoundingClientRect` intersection check).
    - Minimum contrast ratio `>= 4.5:1` on primary body text and buttons across all 7 themes.
    - Zero prohibited trace strings (`(fast=`, `expert=`, `STEP `, `RPC `, `DELTA `) inside `#chatFeed` and `#orbChatFeed`.
    - Captures screenshots into `tools/ui-preview/screenshots/` for visual review.

### 3.5 Always-On Hands-Free Voice & Smart Gating (`voice_gate.rs`, `worker_voice.rs`)
- **Defaults:** `always_on_mic: true` in both `ParadoxAppState::new_default()` and `VoiceRuntime::new()`.
- **Auto-hardware guard:** If no microphone exists or `AudioRecorder::supports_live_vad()` is `false`, disables cleanly once (no retry loop) and sets a calm caption (`"No mic detected — text ready"`).
- **Echo & Typing Guards:**
  - Stops active VAD capture immediately while `local_tts.is_speaking()` or `player.is_playing()`, enforcing a `300 ms` post-speech cooldown.
  - Suspends idle capture while `typing_active == true`.
- **Smart Conversational Gate (`VoiceGate::evaluate`):**
  ```rust
  pub enum GateDecision {
      Stop,                    // Immediate barge-in cancel
      Accept { stripped: String, reason: GateReason }, // Wake | DirectCommand | ActiveWindow | FollowUp
      Ignore(&'static str),    // Side-talk / noise / too short -> DiagEvent only
  }
  ```
  - **Stop phrases (EN + TA):** `stop`, `paradox stop`, `cancel`, `quiet`, `நிறுத்து`, `போதும்`, `வேண்டாம்`.
  - **Wake names:** `paradox`, `hey paradox`, `பாரடாக்ஸ்`, `ஹே பாரடாக்ஸ்` (stripped before routing).
  - **Direct actionable commands:** Passes `route_host_intent` (non-`Chat`) OR `looks_actionable(text)`.
  - **Active conversation window:** `20 seconds` (`Duration::from_secs(20)`) after any accepted user turn or finished Paradox spoken reply; follow-ups inside that window pass through without needing the wake word again (ignoring pure filler like `"um"`, `"uh"`, `"hmm"`, or `< 2` chars).
  - **Otherwise:** `GateDecision::Ignore("ambient_side_talk")` — zero LLM tokens spent, zero UI noise in chat.

### 3.6 Autonomous ToolForge (`forge/mod.rs`, `host_router.rs`, `agent/mod.rs`)
- **Catalog Injection:** `ToolForge::catalog_summary()` returns compact lines (`- <name>: <description> [caps: ...]`, capped to 16 tools) injected into the intent classifier and planner prompts so Paradox **reuses** saved tools before writing a new one.
- **Autonomous Trigger (`HostAction::AutoForgeAndRun(goal)`):**
  - Triggers automatically when:
    1. Existing `ToolForge` tool matches the task → executes immediately (`ForgeRun`), OR
    2. Deterministic OS routing yields `Chat`, `looks_actionable(msg)` is `true`, AND the fast classifier picks `{"action":"auto_forge","arg":"<goal>"}` (for structured/file/data/automation/calculation tasks where a script/tool beats slow blind GUI clicking).
- **Safe Creation & Execution Pipeline:**
  1. Generates tool manifest + source (`Blood` if installed, else `Python` / `PowerShell` / `Node`).
  2. Statically audits capabilities — **strictly subset of `{FsRead, FsWrite, Clock, Process, Env}`**; rejects `Net` or unknown capabilities before writing or spawning.
  3. Checks `CommandPolicy` hard-blocks against generated shell/script strings.
  4. Saves to `<paradox_dir>/forge_tools/<name>/` and runs mandatory JSON-stdio smoke test with hard timeout (`15_000 ms` default, `60_000 ms` max).
  5. Immediately executes tool with the real task input, returns conversational reply via `conversational.rs`, marks `forge_dirty` so the `Forge` tab refreshes live, and records outcome in `self_improve.rs`.
  6. Never dumps raw Python/Blood source code inside chat bubbles; source inspection/delete lives in `Forge`.
- **Single-Retry Self-Repair:** If smoke test fails once with a syntax/runtime stderr message, ToolForge may retry generation once feeding the redacted stderr snippet; if it still fails, explains calmly in chat without leaving a broken tool directory behind.

### 3.7 Cross-Session Memory, Prior-Chat Analysis & Self-Improvement (`self_improve.rs`, `memory.rs`, `views/memory.rs`)
- **Persistent Archive:** Append-only `<paradox_dir>/chat_archive.jsonl` (rotated at `5 MB`, keeping 2 archives) storing `{ts, user, chat_reply, route, domain, app, ok, language, error_kind}` — **strictly scrubbed through `trace_log::redact_secrets`** (never stores API keys, passwords, tokens, or raw screenshots).
- **Distilled Profile (`<paradox_dir>/profile.json`):**
  ```rust
  pub struct UserProfile {
      pub preferred_language: Option<ReplyLang>,
      pub preferred_tone: Option<ToneMode>,
      pub aliases: BTreeMap<String, String>,     // e.g. "music" -> "Apple Music"
      pub learned_hints: Vec<LearnedHint>,       // capped at 20 active hints
      pub turns_since_distill: u32,
      pub last_distilled_ts: Option<String>,
  }
  ```
- **When Distillation Runs:**
  - Automatically after (a) any failed/incomplete task, (b) detected user correction (`"no not that"`, `"wrong app"`, `"still not"`, `"try again"`), or (c) every `10` completed turns.
  - Pure deterministic pass runs offline (counts repeated failures per `domain`/`app`, updates preferred language from last 10 turns, deduplicates hints). When an LLM backend is configured, an optional bounded background distill pass (`max_tokens: 240`, `temperature: 0.0`, `reasoning_effort: "none"`) extracts concise reusable hints (`<= 120` chars each, secret-redacted).
- **Prompt Injection:** `SelfImprover::render_hints_block()` injects at most 8 relevant `learned_hints` + preferred language/tone + saved aliases into `conversational.rs`, `agent/mod.rs`, `skydive.rs`, and `ToolForge` prompts.
- **User Transparency (`views/memory.rs`):** Shows saved facts, preferred language/tone, archive count, active `learned_hints` with individual **Delete** buttons, **Distill Now**, and **Clear Hints** (plus natural chat commands `"what did you learn"`, `"forget hint ..."`).

---

## 4. Contract-First Acceptance Criteria & Regression Matrix

Every one of the 10 features maps to concrete pass/fail verification across **4 layers**: Rust unit tests (CI `--workspace --locked`), Playwright CLI (`tools/ui-preview/`), CI real voice WAV smoke tests, and live native Windows + `tools/paradox-mcp` regression checks.

| # | Feature | Concrete Pass/Fail Acceptance Criteria | Mapped Tests / Gates |
|---|---|---|---|
| 1 | **Natural EN/TA conversation & 100% offline TTS** | Paths (`C:\...`), IPs, URLs, JSON, `(fast=...)`, stack traces, and lists `>2` items never reach TTS verbatim; `piper-ta` produces valid non-empty Tamil WAV (`>= 10_000 B`, RMS `> 0.005`) and `piper` produces valid English WAV; OS-missing fallback speaks EN summary instead of silence. | Rust: `conversational::tests::*`, `voice::tests::*`; CI: `bundle_offline_voice.py` EN + TA WAV smoke tests; Live: round-trip `piper-ta` & `piper` check. |
| 2 | **V1 *Fluid Graphite* UI + 7 themes** | Exact V1 colors/radii/sidebar/topbar/activity-strip rendered in `egui`; all 7 themes switch cleanly at runtime and persist across restart; zero AI-slop stat spam cards. | Rust: `theme::tests::*`, `state::tests::*`; Playwright CLI: all 7 themes screenshot & contrast `>= 4.5:1`. |
| 3 | **Playwright CLI UI & alignment tests** | `node tools/ui-preview/verify_ui.mjs` exits `0` across `1280×720`, `980×680`, `720×520`, `380×300` × 7 themes with zero overflow, zero overlapping controls, and zero trace leakage. | Playwright CLI automated run + screenshot inspection; Live native Win32 screenshot/UIA alignment check. |
| 4 | **Chat-only conversation feed** | `chat_messages` contains zero `STEP`, `RPC`, `DELTA`, `WIN`, `(fast=`, or `expert=` tokens even during multi-step GUI tasks; diagnostics remain accessible in `Settings → Diagnostics`. | Rust: `state::tests::chat_never_contains_diag_tokens`; Playwright CLI DOM assertion; Live MCP `paradox_ui_control_status` + screenshot check. |
| 5 | **Compact floating voice+chat companion** | Collapsed orb is `88×88` bottom-right excluded from capture; expanded bar is `<= 440×400`, displays chat bubbles only + live voice pill + Stop + Deck toggle without button clipping. | Rust: `views::orb` layout bounds test; Playwright CLI `380×300` viewport check; Live Win32 capture check. |
| 6 | **Zero-prompt OS-bound Model Config** | Launching `paradox-ui.exe` with saved `models.osenc.json` activates `LocalAgent` automatically with zero passphrase prompt in Deck; `qwen4-35b-a3b` normalizes to `Qwen/Qwen4-35B-A3B`; `reasoning_effort: "none"` sent for `ModalQwen`; legacy `.env`/vault import works strictly inside `Models`. | Rust: `os_secret::tests::*`, `model_vault::tests::normalize_qwen_id`; Live: launch `paradox-ui.exe` without typing passphrase, verify `control.json` reports `unlocked: true`. |
| 7 | **No console window on Windows launch** | Launching `paradox-ui.exe` from Explorer opens zero console/terminal window; `paradox-ui.exe --self-test` exits `0` and writes summary to `self-test.last.txt` (and prints when run with parent console). | Rust compile (`windows_subsystem = "windows"` on Windows CI target); Live: launch check (zero `conhost`/console window) + `paradox_self_test` MCP check. |
| 8 | **Always-on hands-free voice + gating** | `always_on_mic` defaults to `true`; stop phrases cancel immediately (EN + TA); wake word / direct command / 20s follow-up pass; side-talk (`"pass the salt"`) returns `Ignore`; missing mic disables once cleanly; TTS playback pauses VAD + `300 ms` cooldown. | Rust: `voice_gate::tests::*`; Live: speak/check state transitions and confirm echo guard + silent ignore logs in `DiagEvent`. |
| 9 | **Autonomous ToolForge** | Saved tools appear in `catalog_summary()` and are reused first; new computable/script task triggers `AutoForgeAndRun`, rejects `Net` / unknown caps, enforces timeout & smoke test, cleans up failed temp dir after 1 repair attempt, executes immediately, refreshes `Forge` tab. | Rust: `forge::tests::*` (cap reject, timeout, repair cleanup, reuse catalog); Live: prompt requiring a new helper tool, verify saved in Forge tab & reused on second call. |
| 10 | **Cross-session memory & self-improvement** | `chat_archive.jsonl` persists across reloads with secrets redacted; failure/correction/10-turn triggers update `profile.json`; `learned_hints` capped at `20`, deduped, injected (`<= 8`), and individually deletable in `Memory` tab. | Rust: `self_improve::tests::*`, `memory::tests::*`; Live: restart app, verify prior-chat summary & hint persistence + deletion. |

### Fixed End-to-End Regression Suite (Run Once on Consolidated Release Build)
1. `cargo test --workspace --locked -- --test-threads=1` (Windows & Linux CI matrix) + `bundle_offline_voice.py` EN & TA WAV smoke tests.
2. `node tools/ui-preview/verify_ui.mjs` (Playwright CLI, exit `0`, screenshots reviewed).
3. `tools/paradox-mcp` `eval_suite.py` (14 tools) + `paradox_self_test` (both `paradox-node.exe` & `paradox-ui.exe` 7/7 OK).
4. Live Windows desktop run of upgraded `paradox-ui.exe`:
   - Zero console window on launch; zero Deck Vault Unlock prompt (`unlocked: true` auto-boot).
   - Native OS checks: battery, IP, RAM/CPU, brightness round-trip (restored to original), app launches (`Calculator`, `Paint`, `Notepad`, `Apple Music`).
   - Closed-loop vision check: Notepad write/verify + MS Paint draw (confirming `UIA > 0`, `reasoning_effort: "none"`, chat-only reply with zero steps/traces).
   - Voice check: offline EN + TA WAV synthesis check + always-on voice gate status.
   - Autonomous ToolForge check: create + auto-run + reuse a safe Python helper tool.
   - Memory restart check: confirm distilled preference/hint persists across app restart.
   - Leave OS clean (brightness/wallpaper restored, `.env` untouched).

---

## 5. Rollout & Verification Sequence
1. User approves this written specification.
2. Invoke `writing-plans` → save ordered task plan to `docs/superpowers/plans/2027-01-02-paradox-v2-desktop.md`.
3. Implement all tasks **locally in one batch** (zero intermediate CI builds, zero `Cargo.toml`/`Cargo.lock` changes).
4. Run all local checks (`tools/ui-preview/verify_ui.mjs` Playwright CLI, Python syntax/script checks, `tools/paradox-mcp/eval_suite.py`).
5. Push **one** consolidated commit batch → run `.github/workflows/build-desktop-rust.yml` for BOTH Windows & Linux artifacts.
6. Download/verify Windows release artifact + run the fixed end-to-end regression suite above.
7. Update `README.md` and `walkthrough.md` with exact commit SHA, run ID, artifact IDs, and verified test output.

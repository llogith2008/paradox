# PARADOX v2 Desktop Upgrade Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Deliver all 10 approved PARADOX v2 desktop features (zero-prompt OS-bound model config, console-less Windows launch, V1 *Fluid Graphite* UI + 7 themes + chat-only feed + compact voice/chat orb, Playwright CLI mirror audit, natural EN/TA conversation + 100% offline `piper-ta`/`piper` TTS, hands-free smart-gated voice, autonomous ToolForge, and cross-session self-improving memory) in one clean, modular pass and **one** consolidated GitHub Actions CI build.

**Architecture:** Approach A (layered in-place upgrade) inside the existing `desktop-rust/` Cargo workspace with zero new Rust crate dependencies. Four focused `paradox-node` modules (`conversational.rs`, `voice_gate.rs`, `os_secret.rs`, `self_improve.rs`) and split `paradox-ui` modules (`state.rs`, `worker_voice.rs`, `views/*.rs`) replace monolithic additions inside `app.rs` and `worker.rs`. A standalone `tools/ui-preview/` mirror verifies V1 layout/contrast/alignment via Playwright CLI, and `scripts/build_piper_ta.py` + `scripts/bundle_offline_voice.py` bundle GPL-3.0 `piper1-gpl` as an isolated Tamil TTS sidecar alongside legacy MIT `piper` for English.

**Tech Stack:** Rust (`edition = "2021"`, `eframe`/`egui 0.31`, `tokio 1`, `reqwest 0.12`, `windows-sys 0.59` without `Win32_System_Console`, no `regex`), Python 3.12 (`piper-tts>=1.3.0`, `pyinstaller`), HTML/CSS/JS + Playwright CLI (`tools/ui-preview/`), GitHub Actions (`windows-latest` + `ubuntu-latest`).

**Spec:** [docs/superpowers/specs/2027-01-02-paradox-v2-desktop-design.md](../specs/2027-01-02-paradox-v2-desktop-design.md) (`b466b21`)

## Global Constraints

- **Strict scope freeze:** Implement ONLY the 10 spec features and Decisions #1–#5; zero unrelated refactors.
- **Zero dependency changes:** Do NOT modify `desktop-rust/Cargo.toml` or `desktop-rust/Cargo.lock` (CI runs `cargo test --workspace --locked`).
- **No `regex` crate in `paradox-node`:** All scrubbing/parsing uses pure-Rust string/char scanning.
- **No `Win32_System_Console` feature in `paradox-ui`:** Use `#[link(name = "kernel32")] extern "system" { fn AttachConsole(dw_process_id: u32) -> i32; }` plus `self-test.last.txt`.
- **Windows subprocess hygiene:** Every `Command` sets `CREATE_NO_WINDOW` (`0x0800_0000`) and uses explicit UTF-8 I/O (`from_utf8_lossy` on stdout/stderr).
- **Secrets safety:** Never commit, log, or embed `.env`, `.env2`, `intabox.txt`, API keys, or bearer tokens; pass DPAPI payloads strictly via UTF-8 stdin/stdout.
- **Single consolidated CI build:** No local `cargo` is installed on this host. Commit tasks locally without pushing until Task 12, then push **once** to run `.github/workflows/build-desktop-rust.yml`.
- **Model ID normalization:** `qwen4-35b-a3b` / `qwen/qwen4-35b-a3b` (case-insensitive) → `Qwen/Qwen4-35B-A3B`; `ModalQwen` enforces `"reasoning_effort": "none"`.
- **TTS offline guarantee:** English via MIT `rhasspy/piper` `2023.11.14-2` (`en_US-lessac-medium.onnx`); Tamil via isolated GPL-3.0-or-later `OHF-Voice/piper1-gpl` sidecar (`piper-ta/piper-ta(.exe)`, `ta_IN-google-medium.onnx`) with `LICENSE-GPL-3.0.txt` + `THIRD_PARTY_NOTICES.md`. CI fails closed if either EN or TA WAV smoke test fails (`>= 10_000` B, RMS `> 0.005`).

## Review Focus

1. **Corrupt or empty `models.osenc.json` / wrong Linux key:** Startup must NOT panic, overwrite the corrupt file, or block app launch — must log a `DiagEvent` and surface a clean inline recovery state in `Models` (pinned in Task 1 `os_secret::tests::corrupt_file_is_preserved_and_nonfatal`).
2. **Mixed-script / Tamil+path+IP+code responses fed to TTS:** A Tamil reply containing `C:\Users\logit\...` and a JSON snippet must keep Tamil prose intact while replacing the path/JSON cleanly and capping at `<= 320` chars on a sentence/char boundary without splitting UTF-8 or Tamil combining marks (pinned in Task 2 `conversational::tests::mixed_tamil_path_and_utf8_boundary_safe`).
3. **Rapid voice gate flip-flops / ambient filler inside active 20s window:** `"um"`, `"uh"`, `"hmm"`, or single-char noise inside the 20s active conversation window must still return `Ignore`, while `"நிறுத்து"` or `"paradox stop"` always returns `Stop` even outside the window (pinned in Task 3 `voice_gate::tests::filler_ignored_in_window_and_stop_always_wins`).
4. **Autonomous ToolForge retry leaving broken tool directory or forbidden `Net` import:** A failed smoke test after 1 repair attempt must remove `<root>/<name>/` so `list_tools()` never advertises a broken tool, and `Net` cap must be rejected before writing files (pinned in Task 5 `forge::tests::failed_repair_cleans_up_dir_and_never_leaves_broken_tool`).
5. **Secret leakage into `chat_archive.jsonl` / `profile.json` hints & `ui_prefs.json` corruption:** A user turn containing `Bearer sk-abc...` or `AIza...` must be redacted before archival/distillation, and corrupt `ui_prefs.json` must fall back to `ThemeId::Graphite` / `always_on_mic: true` without panicking (pinned in Task 4 `self_improve::tests::redacts_secrets_in_archive_and_hints` and Task 7 `state::tests::corrupt_ui_prefs_falls_back_cleanly`).

---

## File Map

| Task | Files | Responsibility |
|---|---|---|
| 1 | Create `desktop-rust/crates/paradox-node/src/agent/os_secret.rs`; Modify `model_vault.rs`, `vlm_client.rs` | Zero-prompt DPAPI / Linux `0600` secret storage, legacy `.env`/vault import, `normalize_model_id()`. |
| 2 | Create `desktop-rust/crates/paradox-node/src/agent/conversational.rs`; Modify `voice.rs` | `ConversationalReply`, `ReplyLang`, `ToneMode`, pure-Rust speech scrubber, `piper-ta` sidecar routing & EN fallback. |
| 3 | Create `desktop-rust/crates/paradox-node/src/agent/voice_gate.rs` | Smart hands-free utterance gate (EN+TA stop, wake names, direct command, 20s active window, filler ignore). |
| 4 | Create `desktop-rust/crates/paradox-node/src/agent/self_improve.rs`; Modify `memory.rs` | Append-only redacted `chat_archive.jsonl`, `profile.json`, deterministic/LLM distiller, capped editable `learned_hints`. |
| 5 | Modify `desktop-rust/crates/paradox-node/src/agent/forge/mod.rs`, `host_router.rs` | `catalog_summary()`, `AutoForgeAndRun`, 1-retry self-repair with failed-dir cleanup. |
| 6 | Modify `desktop-rust/crates/paradox-node/src/agent/mod.rs` | Wire `conversational`, `self_improve`, `forge::catalog_summary`, `AutoForgeAndRun`, conversational output in `LocalAgent`. |
| 7 | Create `desktop-rust/crates/paradox-ui/src/state.rs`, `theme.rs` (update), `main.rs` (update) | V1 7-theme tokens, `UiPrefs`, `ChatMessage` vs `DiagEvent`, console-less Windows launch + `AttachConsole` `--self-test`. |
| 8 | Create `desktop-rust/crates/paradox-ui/src/views/{mod,deck,orb,models,forge,memory,settings,modals}.rs`; Shrink `app.rs` | Complete V1 *Fluid Graphite* UI, chat-only feed, compact voice+chat orb, zero-passphrase Models, editable Memory, Diagnostics drawer. |
| 9 | Create `desktop-rust/crates/paradox-ui/src/worker_voice.rs`; Shrink `worker.rs` | `always_on_mic: true` default, `VoiceGate`, echo guard, auto-load `os_secret`, `piper-ta`/Piper status, `Memory`/`SelfImprove` & `Import` commands. |
| 10 | Create `scripts/build_piper_ta.py`, `THIRD_PARTY_NOTICES.md`; Modify `scripts/bundle_offline_voice.py`, `.github/workflows/build-desktop-rust.yml` | Frozen GPL-3.0 `piper-ta` sidecar build + `ta_IN-google-medium.onnx` + fail-closed EN & TA WAV RMS smoke tests. |
| 11 | Create `tools/ui-preview/{index.html,styles.css,app.js,verify_ui.mjs}` | Static V1 HTML/CSS/JS mirror + Playwright CLI audit across 4 viewports × 7 themes + screenshot review. |
| 12 | Push once → CI Windows+Linux → Live MCP & Native Regression Suite → Update `README.md` & `walkthrough.md` | Single consolidated build and full contract verification. |

---

### Task 1: Zero-Prompt OS-Bound Model Config & Provider Rectification

**Files:**
- Create: `desktop-rust/crates/paradox-node/src/agent/os_secret.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/model_vault.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/vlm_client.rs`

**Interfaces:**
- Produces:
  - `model_vault::normalize_model_id(kind: ProviderKind, raw: &str) -> String`
  - `os_secret::default_os_models_path() -> PathBuf` (`<paradox_dir>/models.osenc.json`)
  - `os_secret::save_os_models(path: &Path, cfg: &ModelVaultConfig) -> Result<(), NodeError>`
  - `os_secret::load_os_models(path: &Path) -> Result<Option<ModelVaultConfig>, NodeError>` (`Ok(None)` when absent, `Err` without mutating file when corrupt)
  - `os_secret::import_from_env_file(path: &Path) -> Result<ModelVaultConfig, NodeError>`
  - `os_secret::migrate_legacy_vault(vault_path: &Path, passphrase: &str, out_path: &Path) -> Result<ModelVaultConfig, NodeError>`

- [ ] **Step 1: Write unit tests in `model_vault.rs` and `os_secret.rs`**
  - `model_vault::tests::normalize_qwen_id`: `"qwen4-35b-a3b"` → `"Qwen/Qwen4-35B-A3B"`, `"QWEN/qwen4-35b-a3b"` → `"Qwen/Qwen4-35B-A3B"`, Gemini `"models/gemini-3-flash-preview"` → `"gemini-3-flash-preview"`.
  - `os_secret::tests::envelope_roundtrip_and_env_import`: temp dir round-trip (Windows DPAPI on Windows / `linux_local_v1` `0600` key on Linux), verify `.env` parser maps `MODAL_BASE_URL`, `MODAL_MODEL`, `MODAL_API_KEY`, `MODAL_KEY`, `MODAL_SECRET`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, and verify `normalize_model_id` ran.
  - `os_secret::tests::corrupt_file_is_preserved_and_nonfatal`: write `"{bad json"` to `models.osenc.json`, assert `load_os_models` returns `Err` AND file bytes remain identical.
- [ ] **Step 2: Implement `normalize_model_id` in `model_vault.rs` and invoke it in `validate()` and `vlm_client.rs`**
  - Ensure `HttpVlmClient::openai_chat_url`/payload uses `normalize_model_id(self.cfg.kind, &self.cfg.model)` and keeps `"reasoning_effort": "none"` for `ProviderKind::ModalQwen`.
- [ ] **Step 3: Implement `os_secret.rs`**
  - Envelope JSON: `{"scheme":"win_dpapi"|"linux_local_v1","version":1,"ciphertext_b64":"..."}`.
  - Windows uses PowerShell `ProtectedData::Protect/Unprotect` (`CurrentUser`) over UTF-8 stdin/stdout with `CREATE_NO_WINDOW` (`0x0800_0000`) — zero secrets in args/env.
  - Linux uses `paradox_crypto::EncryptedVault` with 32-byte key from `secret-tool lookup service paradox account models-key` or `<parent>/models.local.key` (`0600`).
  - Atomic write via `.tmp` + `rename`.
- [ ] **Step 4: Commit locally (no push)**
  - `git add desktop-rust/crates/paradox-node/src/agent/{os_secret.rs,model_vault.rs,vlm_client.rs}`
  - `git commit -m "feat(models): add OS-bound zero-prompt storage and model ID normalization"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-node --locked os_secret model_vault` → PASS.

---

### Task 2: Natural EN/TA Conversation Layer & Offline `piper-ta` TTS Routing

**Files:**
- Create: `desktop-rust/crates/paradox-node/src/agent/conversational.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/voice.rs`

**Interfaces:**
- Produces:
  - `conversational::ReplyLang { En, Ta, Tanglish }` with `detect(text: &str) -> ReplyLang`, `as_hint(self) -> &'static str`, `from_pref(pref: &str) -> Option<ReplyLang>`
  - `conversational::ToneMode { Friend, Concise, Professional, Coach }` with `label(self) -> &'static str`, `prompt_directive(self) -> &'static str`
  - `conversational::ConversationalReply { pub chat_text: String, pub spoken_text: String, pub tech_detail: String, pub language: ReplyLang }`
  - `conversational::format_turn_reply(user_text: &str, raw_reply: &str, lang_pref: Option<ReplyLang>, tone: ToneMode, failed: bool) -> ConversationalReply`
  - `conversational::to_spoken_text(raw: &str, lang: ReplyLang, user_asked_ip: bool) -> String`
  - `conversational::strip_step_counters(raw: &str) -> String`
  - `voice::LocalTtsStatus` extended with `pub ta_sidecar_ready: bool`, `pub ta_runtime: String`
  - `voice::LocalTts::speak_async_with_fallback(&self, spoken_text: &str, en_fallback: &str, lang_hint: &str) -> Result<(), NodeError>`

- [ ] **Step 1: Write unit tests in `conversational.rs` and `voice.rs`**
  - `conversational::tests::scrubs_paths_ips_json_fences_and_counters`: verify `C:\Users\logit\Downloads\minato.png`, `/home/user/a.txt`, `https://example.com/a/b`, ```` ```ps1\n...\n``` ````, `{"ok":true}`, `(fast=2 · expert=1)`, `exit=0`, `192.168.1.4` (when user did NOT ask for IP) are replaced/stripped; when user asked `"what is my ip"`, IP stays readable.
  - `conversational::tests::summarizes_lists_and_errors_conversationally`: 5-item bullet list becomes concise spoken summary (`"I found 5 items, starting with ..."`), `"HTTP 503"` becomes calm retry guidance in `En`, `Ta`, and `Tanglish`.
  - `conversational::tests::mixed_tamil_path_and_utf8_boundary_safe`: Tamil text + `C:\Users\logit\pic.png` + 400-char Tamil sentence caps at `<= 320` chars on a valid UTF-8 boundary (zero panic, zero broken Tamil codepoint, path replaced cleanly).
  - `voice::tests::detects_language_routing_and_stop_phrases_ta`: verifies `ta` routing check + `is_voice_stop_phrase("நிறுத்து")` and `is_voice_stop_phrase("போதும்")`.
- [ ] **Step 2: Implement `conversational.rs` (pure Rust, zero `regex`)**
  - Clean token/char scanners for drive paths (`X:\...`), POSIX paths (`/home/...`, `/usr/...`, `/etc/...`, `/var/...`, `/tmp/...`), IPv4 quads, code fences, JSON blocks, `(fast=... · expert=...)`, and bullet lists.
  - Warm natural templates for common OS actions (opened app, brightness/volume/wallpaper changed, error retry) across `En`, `Ta`, and `Tanglish`, adapted to `ToneMode`.
- [ ] **Step 3: Update `voice.rs`**
  - Detect `<exe_dir>/piper-ta/piper-ta(.exe)` + `<exe_dir>/models/tts/ta_IN-google-medium.onnx` (`ta_sidecar_ready`).
  - Route Tamil Unicode / `ta` hint to `piper-ta` via UTF-8 stdin + `--output-file <tmp_wav>` (`CREATE_NO_WINDOW`).
  - Route English/Latin to legacy `piper` (`en_US-lessac-medium.onnx`).
  - If Tamil sidecar absent AND OS speech lacks Tamil voice (dev build only), fall back to `en_fallback` on Piper EN so the user never hears silence.
  - Extend `is_voice_stop_phrase` with Tamil stop words (`நிறுத்து`, `போதும்`, `வேண்டாம்`).
- [ ] **Step 4: Commit locally (no push)**
  - `git commit -m "feat(voice): add conversational speech scrubber and offline piper-ta routing"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-node --locked conversational voice` → PASS.

---

### Task 3: Smart Hands-Free Voice Gate (`voice_gate.rs`)

**Files:**
- Create: `desktop-rust/crates/paradox-node/src/agent/voice_gate.rs`

**Interfaces:**
- Consumes: `voice::is_voice_stop_phrase`, `host_router::route_host_intent`, `host_router::looks_actionable`, `host_router::HostAction`
- Produces:
  - `voice_gate::GateReason { Wake, DirectCommand, ActiveWindow }`
  - `voice_gate::GateDecision { Stop, Accept { stripped: String, reason: GateReason }, Ignore(&'static str) }`
  - `voice_gate::VoiceGate` (`new(window: Duration)`, `default()` = `20s`, `mark_engaged(&mut self, now: Instant)`, `is_window_active(&self, now: Instant) -> bool`, `evaluate(&mut self, text: &str, now: Instant) -> GateDecision`)

- [ ] **Step 1: Write unit tests in `voice_gate.rs`**
  - `wake_word_strips_en_and_ta_prefix`: `"Hey Paradox open calculator"` → `Accept("open calculator", Wake)`; `"பாரடாக்ஸ் ஒலி குறை"` → `Accept("ஒலி குறை", Wake)`.
  - `direct_command_passes_without_wake_or_window`: `"open notepad"` → `Accept(_, DirectCommand)`.
  - `side_talk_ignored_outside_window`: `"pass the salt bro"` → `Ignore("ambient_side_talk")`.
  - `followup_accepted_within_20s_window_and_rejected_after`: after `mark_engaged(t0)`, `"make it warmer"` passes at `t0 + 19s`, ignored at `t0 + 21s`.
  - `filler_ignored_in_window_and_stop_always_wins`: `"um"`, `"uh"`, `"hmm"`, `"a"` return `Ignore("filler")` even inside 20s window; `"stop"` and `"நிறுத்து"` return `Stop` outside window.
- [ ] **Step 2: Implement `voice_gate.rs`**
- [ ] **Step 3: Commit locally (no push)**
  - `git commit -m "feat(voice): add smart conversational VoiceGate with 20s active window"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-node --locked voice_gate` → PASS.

---

### Task 4: Cross-Session Memory Archive & Self-Improvement Distiller (`self_improve.rs`)

**Files:**
- Create: `desktop-rust/crates/paradox-node/src/agent/self_improve.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/memory.rs`

**Interfaces:**
- Consumes: `trace_log::redact_secrets`, `conversational::{ReplyLang, ToneMode}`, `memory::TaskDomain`
- Produces:
  - `self_improve::LearnedHint { pub id: String, pub text: String, pub domain: String, pub hits: u32, pub updated_ts: String }`
  - `self_improve::UserProfile { pub preferred_language: Option<ReplyLang>, pub preferred_tone: Option<ToneMode>, pub aliases: BTreeMap<String, String>, pub learned_hints: Vec<LearnedHint>, pub turns_since_distill: u32, pub last_distilled_ts: Option<String>, pub archive_count: u64 }`
  - `self_improve::ArchiveEntry { pub ts: String, pub user: String, pub chat_reply: String, pub route: String, pub domain: String, pub app: Option<String>, pub ok: bool, pub language: ReplyLang, pub error_kind: Option<String> }`
  - `self_improve::SelfImprover` (`load(dir: PathBuf)`, `load_default()`, `record_turn(&mut self, entry: ArchiveEntry)`, `should_distill(&self, user: &str, ok: bool) -> bool`, `distill_deterministic(&mut self) -> bool`, `apply_llm_hints(&mut self, hints: Vec<(String, String)>)`, `delete_hint(&mut self, id: &str) -> bool`, `clear_hints(&mut self)`, `profile(&self) -> &UserProfile`, `render_hints_block(&self) -> String`)
  - `self_improve::is_correction_phrase(text: &str) -> bool`
  - `self_improve::handle_self_improve_command(si: &mut SelfImprover, raw: &str) -> Option<String>` (`"what did you learn"`, `"forget hint ..."`)

- [ ] **Step 1: Write unit tests in `self_improve.rs`**
  - `redacts_secrets_in_archive_and_hints`: turn containing `Bearer sk-secret1234567890` and `AIzaSySecret1234567890` writes only `[REDACTED]` into `chat_archive.jsonl` and `profile.json`.
  - `distills_failures_corrections_and_caps_hints_at_20`: 25 distinct hints + repeated duplicates → `learned_hints.len() == 20`, duplicates merged (`hits` incremented), `render_hints_block()` emits `<= 8` lines.
  - `delete_hint_and_reload_persists`: delete hint by `id`, reload from disk, verify removed and `archive_count` preserved.
  - `detects_rotation_and_language_preference`: verifies `chat_archive.jsonl` rotation threshold helper and majority language inference over last 10 turns.
- [ ] **Step 2: Implement `self_improve.rs`**
  - Rotate `chat_archive.jsonl` at `5 MB` keeping `.1` and `.2`.
  - Persist `profile.json` atomically (`.tmp` + `rename`).
- [ ] **Step 3: Add thin optional helper getter on `memory.rs` (`snapshot_summary(&self) -> Vec<(String, String)>`)** without altering existing `MemoryStore` behavior or tests.
- [ ] **Step 4: Commit locally (no push)**
  - `git commit -m "feat(memory): add redacted chat archive and self-improvement distiller"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-node --locked self_improve memory` → PASS.

---

### Task 5: Autonomous ToolForge Catalog, Trigger & Self-Repair Cleanup

**Files:**
- Modify: `desktop-rust/crates/paradox-node/src/agent/forge/mod.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/host_router.rs`

**Interfaces:**
- Produces:
  - `ToolForge::catalog_summary(&self, max_items: usize) -> String` (`- <name>: <description> [caps: ...]` capped to `max_items`)
  - `ToolForge::create_and_verify_or_cleanup(&self, manifest: ToolManifest, source: &str, test_input: Value) -> Result<ToolManifest, NodeError>` (deletes `<root>/<name>/` if verification/smoke test fails so no broken tool remains!)
  - `HostAction::AutoForgeAndRun(String)` in `host_router.rs`

- [ ] **Step 1: Write unit tests in `forge/mod.rs`**
  - `catalog_summary_lists_and_caps_tools`: registers 3 tools, checks `catalog_summary(2)` includes 2 lines with description + cap badges.
  - `failed_repair_cleans_up_dir_and_never_leaves_broken_tool`: attempts creating a Python tool that raises `SyntaxError`, asserts `Err` AND `!root.join("broken_tool").exists()` AND `list_tools()` excludes it; attempts `Net` cap and asserts rejected before creating dir.
- [ ] **Step 2: Implement `catalog_summary()` and `create_and_verify_or_cleanup()` in `forge/mod.rs` + add `HostAction::AutoForgeAndRun(String)` in `host_router.rs`**
- [ ] **Step 3: Commit locally (no push)**
  - `git commit -m "feat(forge): add catalog summary, AutoForgeAndRun route, and failed-tool cleanup"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-node --locked forge host_router` → PASS.

---

### Task 6: Wire New Modules Into `LocalAgent` (`agent/mod.rs`)

**Files:**
- Modify: `desktop-rust/crates/paradox-node/src/agent/mod.rs`

**Interfaces:**
- Consumes: Tasks 1–5 (`conversational`, `voice_gate`, `os_secret`, `self_improve`, `forge::catalog_summary`, `HostAction::AutoForgeAndRun`)
- Produces:
  - Re-exports all public types from `conversational`, `voice_gate`, `os_secret`, `self_improve`.
  - `LocalAgent::handle_chat_rich<F, G>(...) -> LocalTurnRichOutcome` (`Reply(ConversationalReply)` | `NeedsCommandApproval { command, reason }`) while keeping `handle_chat` / `handle_chat_with_hooks` returning `LocalTurnOutcome` (with clean `chat_text`, zero `(fast=... · expert=...)`!).
  - `LocalAgent::set_tone(&self, tone: ToneMode)` / `set_lang_pref(&self, pref: Option<ReplyLang>)`
  - `LocalAgent::self_improver_snapshot(&self) -> UserProfile`
  - `LocalAgent::delete_learned_hint(&self, id: &str) -> bool`
  - `LocalAgent::clear_learned_hints(&self)`
  - `LocalAgent::distill_now(&self) -> bool`
  - `LocalAgent::recent_archive_entries(&self, limit: usize) -> Vec<ArchiveEntry>`

- [ ] **Step 1: Add unit test in `agent/mod.rs`**
  - `local_agent_returns_clean_chat_and_triggers_auto_forge`: verifies mock classifier returning `{"action":"auto_forge","arg":"sum numbers"}` creates, smoke-tests, executes, reuses on 2nd run, records redacted archive entry, and returns `chat_text` with zero `(fast=`, `expert=`, or source code dump; verifies `spoken_text` scrubs raw paths.
- [ ] **Step 2: Wire `conversational`, `self_improve`, `ToolForge::catalog_summary`, 1-retry self-repair in `run_forge_create`, and `AutoForgeAndRun` inside `agent/mod.rs`**
  - Inject `self_improve.render_hints_block()` + `forge.catalog_summary(16)` into classifier, chat, and ToolForge prompts.
  - Run `self_improve.distill_deterministic()` on failure / correction / every 10 turns; keep `handle_chat_with_hooks` stripping `(fast=... · expert=...)` from user-facing replies (kept strictly in `tech_detail` / `logger`).
  - Handle `"what did you learn"` / `"forget hint ..."` via `handle_self_improve_command`.
- [ ] **Step 3: Commit locally (no push)**
  - `git commit -m "feat(agent): wire conversational replies, auto-forge loop, and self-improving memory"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-node --locked` → PASS.

---

### Task 7: V1 7-Theme System, Separated State & Console-Less Windows Entrypoint

**Files:**
- Modify: `desktop-rust/crates/paradox-ui/src/main.rs`
- Modify: `desktop-rust/crates/paradox-ui/src/theme.rs`
- Create: `desktop-rust/crates/paradox-ui/src/state.rs`

**Interfaces:**
- Produces:
  - `theme::ThemeId { Graphite, Midnight, Emerald, Amber, Crimson, Slate, Frost }` (`all()`, `label()`, `swatch()`, `id_str()`, `from_id_str()`, `palette(self) -> ThemePalette`, `apply_theme(ctx, theme_id)`)
  - `state::UiPrefs { pub theme: ThemeId, pub tone: ToneMode, pub lang_pref: String, pub sidebar_open: bool, pub always_on_mic: bool, pub auto_speak: bool }` + `load(path)` / `save(path)` / `default_prefs_path()`
  - `state::ChatMessage { pub role: ChatRole, pub text: String, pub language: ReplyLang, pub ts: String }`
  - `state::DiagEvent { pub level: LogLevel, pub tag: &'static str, pub text: String, pub ts: String }`
  - `state::DeckTab { Chat, Models, Forge, Memory, Settings }`
  - `state::ParadoxAppState` with `push_chat(&mut self, role, text, language)` (scrubs any stray `(fast=...)` / `STEP` prefix), `push_diag(&mut self, level, tag, text)`, `always_on_mic: true` default, `ui_prefs: UiPrefs`, `models_ready: bool`, `profile_snapshot: UserProfile`, `diag_open: bool`, focus timer fields.

- [ ] **Step 1: Write unit tests in `theme.rs` and `state.rs`**
  - `theme::tests::all_seven_v1_themes_apply_exact_accents`: checks `Graphite` `#3b82f6`, `Midnight` `#9d8cff`, `Emerald` `#30d158`, `Amber` `#ff9f0a`, `Crimson` `#ff453a`, `Slate` `#5ac8fa`, `Frost` `#007aff` + light bg `#f4f5f7`.
  - `state::tests::chat_never_contains_diag_tokens`: pushes `STEP`, `RPC`, `DELTA`, `WIN`, and a reply containing `(fast=2 · expert=1)`; asserts `chat_messages` contains zero diagnostic tags and zero `(fast=`/`expert=`, while `diag_events` captures all technical events.
  - `state::tests::corrupt_ui_prefs_falls_back_cleanly`: corrupt JSON in `ui_prefs.json` → returns `ThemeId::Graphite` and `always_on_mic: true` without panicking.
  - `state::tests::defaults_enable_hands_free_voice`: asserts `always_on_mic == true`, `auto_speak == true`, `deck_tab == DeckTab::Chat`.
- [ ] **Step 2: Implement `theme.rs`, `state.rs`, and update `main.rs`**
  - `main.rs`: `#![cfg_attr(target_os = "windows", windows_subsystem = "windows")]`, `#[cfg(target_os = "windows")] #[link(name = "kernel32")] extern "system" { fn AttachConsole(dw_process_id: u32) -> i32; }`, call `AttachConsole(0xFFFF_FFFF)` on `--self-test`, write summary to `<log_dir>/self-test.last.txt`.
- [ ] **Step 3: Commit locally (no push)**
  - `git commit -m "feat(ui): add V1 7-theme tokens, chat/diag state split, and console-less launch"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-ui --locked theme state` → PASS.

---

### Task 8: Modular V1 *Fluid Graphite* Views (`views/*`) & Thin `app.rs`

**Files:**
- Create: `desktop-rust/crates/paradox-ui/src/views/mod.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/deck.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/orb.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/models.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/forge.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/memory.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/settings.rs`
- Create: `desktop-rust/crates/paradox-ui/src/views/modals.rs`
- Modify: `desktop-rust/crates/paradox-ui/src/app.rs` (shrink to `< 500` lines shell)

**Interfaces:**
- Consumes: Task 7 (`theme`, `state`) + `UiCommand` / `UiEvent` from Task 9 (define exact enum additions cleanly before coding Task 9 or in sync: `ModelsReady`, `SaveOsModels`, `ImportEnvModels`, `ImportLegacyVault`, `SetUiPrefs`, `RefreshMemory`, `DeleteLearnedHint`, `ClearLearnedHints`, `DistillNow`, `SetTone`, `SetLangPref`, `SystemStatsUpdated`).
- Produces: Clean `views::*` render functions each `< 350` lines with zero cross-view coupling, chat-only bubbles in `deck.rs` & `orb.rs`, collapsed orb `88×88` / expanded `380×300` (min `320×220`, max `440×400`), zero passphrase box in Deck or Models primary view.

- [ ] **Step 1: Add layout/state tests inside `views/orb.rs` and `views/deck.rs`**
  - Verify orb size constants (`ORB_CIRCLE_SIZE == (88, 88)`, `ORB_CHAT_MAX_SIZE <= (440, 400)`), and verify `orb` message filter returns only `ChatMessage` (never `DiagEvent`).
- [ ] **Step 2: Create `views/{mod,deck,orb,models,forge,memory,settings,modals}.rs`**
  - `deck.rs`: V1 topbar (48px, brand dot, status pill, `Share screen`, `More` → `Diagnostics`/`Logs`, `Float`, `Stop`), collapsible `256px` sidebar (System LEDs + compact CPU/RAM/Disk/Battery bars, Model summary + Tone + 7 Theme swatches, Stream efficiency, Voice toggles + Language dropdown, Focus timer `25:00`), Activity strip (38px core orb + status + search), Segmented tabs (`Chat`, `Models`, `Forge`, `Memory`, `Settings`), spacious chat-only bubbles + starter chips (EN + Tanglish) + bottom composer (no `Unlock Models` banner!).
  - `orb.rs`: Bottom-right `88×88` aurora orb + compact `380×300` mini voice+chatbox (chat-only bubbles, live voice state pill, input, `Send`, `Stop`, `Deck`, collapse).
  - `models.rs`: Zero-passphrase OS-bound cards (`Fast`, `Expert`, `Fallback`), `Test Connection`, `Save`, offline Voice status badges (`TinyASR EN/TA`, `Piper EN`, `Piper-TA TA`), plus subtle `Import .env` and `Import legacy vault` secondary buttons.
  - `forge.rs`: ToolForge catalog, runtime/capability badges, inline JSON runner, Delete, autonomous status note.
  - `memory.rs`: Preferred language/tone, archive count, saved facts, active `learned_hints` with per-hint Delete, `Distill Now`, `Clear Hints`.
  - `settings.rs`: Command Policy selector, **Diagnostics** live log drawer (`diag_events` + `Clear` + `Open Logs`), optional Remote Cloud VM plugin (OFF by default), Devices/TOTP.
  - `modals.rs`: Local command & remote approval modals (Esc denies).
- [ ] **Step 3: Shrink `app.rs` to thin `eframe::App` shell calling `views::*` + draining events**
- [ ] **Step 4: Commit locally (no push)**
  - `git commit -m "feat(ui): implement modular V1 Fluid Graphite views and compact voice orb"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-ui --locked` → PASS.

---

### Task 9: Split `worker_voice.rs` & Auto-Boot `worker.rs`

**Files:**
- Create: `desktop-rust/crates/paradox-ui/src/worker_voice.rs`
- Modify: `desktop-rust/crates/paradox-ui/src/worker.rs`

**Interfaces:**
- Consumes: Tasks 1–8 (`os_secret`, `voice_gate::VoiceGate`, `conversational`, `self_improve`, `LocalAgent` rich API, `LocalTts::speak_async_with_fallback`)
- Produces: `worker_voice::{VoiceRuntime, VoiceUiState, poll_always_on_vad, dispatch_local_voice_clip, speak_reply_async}` + slimmed `worker.rs` auto-loading `models.osenc.json` on startup, exposing lightweight 10s system stats polling, and handling all new `UiCommand`/`UiEvent` variants.

- [ ] **Step 1: Write `worker_voice.rs`**
  - Default `always_on_mic: true`; instantiate `VoiceGate::default()` (`20s` window).
  - Inside `dispatch_local_voice_clip`: run `VoiceGate::evaluate(&text, Instant::now())`; on `Stop` cancel immediately; on `Ignore(reason)` emit `UiEvent::Diag` only (zero chat bubble, zero LLM call); on `Accept { stripped, .. }` route `stripped` through `LocalAgent::handle_chat_rich`, emit `UiEvent::ChatMessage` (`chat_text` only) + `UiEvent::Diag` (`tech_detail`), mark gate engaged after reply, speak `spoken_text` with `en_fallback` via `speak_async_with_fallback`.
  - Keep TTS echo guard (`300 ms` cooldown), typing pause, and graceful single-shot disable if mic missing.
- [ ] **Step 2: Update `worker.rs`**
  - Auto-load `os_secret::load_os_models(&default_os_models_path())` at startup → immediately instantiate `TwoBrainRouter` + `LocalAgent` + flip `control_shared.vault_unlocked = true` + emit `UiEvent::ModelsReady`.
  - Wire `SaveOsModels`, `ImportEnvModels`, `ImportLegacyVault`, `RefreshMemory`, `DeleteLearnedHint`, `ClearLearnedHints`, `DistillNow`, `SetTone`, `SetLangPref`, and periodic 10s background system stats (`SystemStatsUpdated`).
  - Keep `control_api.rs` working unchanged (`POST /prompt` returns clean `chat_text` + logs `tech_detail`).
- [ ] **Step 3: Commit locally (no push)**
  - `git commit -m "feat(worker): extract worker_voice with VoiceGate and auto-load OS models"`
- [ ] **CI Gate (deferred to Task 12):** `cargo test -p paradox-ui --locked` → PASS.

---

### Task 10: Isolated GPL-3.0 `piper-ta` Offline Tamil Sidecar & CI Smoke Tests

**Files:**
- Create: `scripts/build_piper_ta.py`
- Create: `THIRD_PARTY_NOTICES.md`
- Modify: `scripts/bundle_offline_voice.py`
- Modify: `.github/workflows/build-desktop-rust.yml`

**Interfaces:**
- Produces: `<bundle>/piper-ta/piper-ta(.exe)` accepting `--model <onnx> --output-file <wav>` with UTF-8 text on `stdin`, `<bundle>/models/tts/ta_IN-google-medium.onnx` (+ `.onnx.json`), `<bundle>/piper-ta/LICENSE-GPL-3.0.txt`, `<bundle>/THIRD_PARTY_NOTICES.md`.

- [ ] **Step 1: Write `scripts/build_piper_ta.py` and `THIRD_PARTY_NOTICES.md`**
  - CLI parses `--model` and `--output-file` (and accepts `--output_file` alias), reads UTF-8 from `sys.stdin.buffer`, invokes `piper.PiperVoice.load(model_path)` + `voice.synthesize_wav(text, wf)`, exits `0` on valid WAV.
  - `THIRD_PARTY_NOTICES.md` documents MIT (`rhasspy/piper`), Apache-2.0 (`TinyASR`), and GPL-3.0-or-later (`OHF-Voice/piper1-gpl` / `espeak-ng`) sidecar boundary with source URL `https://github.com/OHF-Voice/piper1-gpl`.
- [ ] **Step 2: Update `scripts/bundle_offline_voice.py`**
  - Add `PIPER_TA_VOICES` (`ta/ta_IN/google/medium/ta_IN-google-medium.onnx` + `.onnx.json`).
  - Add `build_piper_ta_sidecar(repo_root, bundle_dir, work_dir)` running `pip install --upgrade "piper-tts>=1.3.0" pyinstaller` and `pyinstaller --noconfirm --onedir --name piper-ta --collect-all piper --console scripts/build_piper_ta.py`, copying `dist/piper-ta` → `<bundle>/piper-ta` and notices/license.
  - Upgrade `run_smoke_tests` to verify **both** English (`piper`) AND Tamil (`piper-ta` on `"வணக்கம், நான் பாரடாக்ஸ். உங்கள் உதவிக்கு தயாராக இருக்கிறேன்."`) produce WAVs `>= 10_000` bytes with RMS PCM amplitude `> 0.005` (fail-closed!).
- [ ] **Step 3: Update `.github/workflows/build-desktop-rust.yml`**
  - Add `"scripts/build_piper_ta.py"` and `"THIRD_PARTY_NOTICES.md"` to `paths:` triggers.
  - Keep `timeout-minutes: 15` (safe margin for PyInstaller on Windows runner) and `--locked`.
- [ ] **Step 4: Run local syntax check**
  - Run: `python -m py_compile scripts/build_piper_ta.py scripts/bundle_offline_voice.py`
  - Expected: exit `0`.
- [ ] **Step 5: Commit locally (no push)**
  - `git commit -m "feat(voice-bundle): add isolated piper-ta GPL-3.0 sidecar and EN+TA WAV smoke tests"`

---

### Task 11: V1 HTML/CSS/JS Spec Mirror & Playwright CLI Audit (`tools/ui-preview/`)

**Files:**
- Create: `tools/ui-preview/index.html`
- Create: `tools/ui-preview/styles.css`
- Create: `tools/ui-preview/app.js`
- Create: `tools/ui-preview/verify_ui.mjs`

**Interfaces:**
- Produces: Static zero-CDN V1 mirror matching `theme.rs` + `views/*` tokens/layouts across `Chat`, `Models`, `Forge`, `Memory`, `Settings` (+ Diagnostics drawer), and `Orb` (collapsed + expanded), verified by `verify_ui.mjs`.

- [ ] **Step 1: Create `tools/ui-preview/{index.html,styles.css,app.js}`** matching exact V1 tokens, 7 theme palettes, zero AI-slop cards, chat-only bubbles, compact orb chatbox, and zero-passphrase Models view.
- [ ] **Step 2: Create `tools/ui-preview/verify_ui.mjs`**
  - Launches headless Playwright browser against local `file://` or built-in `http.createServer` on `127.0.0.1:0`.
  - Sweeps viewports `1280×720`, `980×680`, `720×520`, and `380×300` (floating orb) × all 7 themes.
  - Asserts: zero horizontal overflow, zero overlapping/clipped controls in header/sidebar/composer/orb, WCAG contrast `>= 4.5:1` on primary text/buttons across all 7 themes, zero `(fast=`/`expert=`/`STEP `/`RPC `/`DELTA ` strings inside `#chatFeed` & `#orbChatFeed`, and saves screenshots under `tools/ui-preview/screenshots/`.
- [ ] **Step 3: Run Playwright CLI locally (`npx --yes playwright ...` or installed Playwright)**
  - Run: `node tools/ui-preview/verify_ui.mjs` (installing Playwright runner in temp/npx if needed, zero repo lockfile pollution).
  - Expected: exit `0`; inspect saved screenshots via `read_file` and fix any alignment/spacing/contrast issue found (syncing any visual fix back to `theme.rs` / `views/*`).
- [ ] **Step 4: Commit locally (no push)**
  - `git commit -m "test(ui): add V1 Fluid Graphite Playwright mirror and alignment audit"`

---

### Task 12: Single Consolidated CI Build, Live Regression Suite & Docs

**Files:**
- Modify: `README.md`
- Update artifact: `walkthrough.md`

- [ ] **Step 1: Pre-push local check**
  - Run: `python -m py_compile scripts/build_piper_ta.py scripts/bundle_offline_voice.py; python tools/paradox-mcp/eval_suite.py; git diff --name-only origin/main | Select-String -Pattern "Cargo\.(toml|lock)"`
  - Expected: py_compile exit `0`, `MCP_EVAL_OK 14`, **empty** output for `Cargo.toml`/`Cargo.lock`.
- [ ] **Step 2: Single consolidated push → GitHub Actions**
  - Push all Tasks 1–11 commits together in ONE `git push origin main`.
  - Watch `.github/workflows/build-desktop-rust.yml` until BOTH `windows-latest` and `ubuntu-latest` jobs succeed (including `cargo test --workspace --locked -- --test-threads=1` and real EN + TA WAV RMS smoke tests).
  - If any compile/test failure occurs, fix the root cause cleanly before re-running.
- [ ] **Step 3: Download Windows artifact & run fixed regression suite**
  - Extract artifact cleanly to `C:\Users\logit\Downloads\paradox-desktop-windows-x86_64` (preserving user config/env!).
  - Verify `paradox-ui.exe --self-test` exits `0` and writes `self-test.last.txt` (with zero black console window on normal Explorer launch).
  - Run `tools/paradox-mcp` regression suite (`paradox_self_test`, zero-prompt `unlocked: true` auto-boot, battery/IP/RAM/CPU/brightness round-trip restored, app launches, Notepad/Paint vision check confirming `UIA > 0` + `reasoning_effort: "none"` + chat-only reply, EN+TA offline TTS WAV check, autonomous ToolForge create+run+reuse, memory restart persistence).
  - Inspect live native `paradox-ui.exe` Deck & Orb screenshots for alignment.
  - Restore OS state (brightness, wallpaper) and confirm `.env` untouched.
- [ ] **Step 4: Update `README.md` and `walkthrough.md` with exact commit SHA, run ID, artifact IDs, and test outputs.**

---

## Self-Review

1. **Spec coverage:**
   - Feature 1 (EN/TA conversational + offline `piper-ta`/`piper`): Tasks 2, 6, 10.
   - Feature 2 (V1 *Fluid Graphite* + 7 themes): Tasks 7, 8.
   - Feature 3 (Playwright CLI UI audit): Task 11.
   - Feature 4 (Chat-only feed): Tasks 6, 7, 8, 9, 11.
   - Feature 5 (Compact floating orb voice+chatbox): Tasks 8, 11.
   - Feature 6 (Zero-prompt OS-bound Model Config + normalization): Tasks 1, 8, 9.
   - Feature 7 (No Windows console window + `--self-test` `AttachConsole`): Task 7.
   - Feature 8 (Always-on hands-free voice + `VoiceGate`): Tasks 3, 7, 9.
   - Feature 9 (Autonomous ToolForge + cleanup + reuse): Tasks 5, 6, 8.
   - Feature 10 (Cross-session memory archive + self-improvement): Tasks 4, 6, 8, 9.
   - Guardrails (no `Cargo.toml`/`Cargo.lock` edits, de-monolith split, UTF-8/no-`regex`/no-`Win32_System_Console`, single consolidated CI build): Global Constraints + Tasks 1–12.
2. **Type & interface consistency:** Checked `normalize_model_id`, `ConversationalReply`/`ReplyLang`/`ToneMode`, `VoiceGate`/`GateDecision`, `SelfImprover`/`UserProfile`/`LearnedHint`, `catalog_summary`/`create_and_verify_or_cleanup`/`AutoForgeAndRun`, `ThemeId`/`UiPrefs`/`ChatMessage`/`DiagEvent`/`DeckTab`, and `speak_async_with_fallback` across every consuming task.
3. **Review Focus:** All 5 high-risk failure modes are explicitly pinned with named tests in Tasks 1, 2, 3, 4, 5, and 7.
4. **Proportion:** Crisp, unambiguous task specs with zero transcripts and zero TBDs.

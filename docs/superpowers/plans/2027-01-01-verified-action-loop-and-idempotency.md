# Verified Action Loop, Idempotency & Persistent Trace Logs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ensure every local PARADOX cursor/keyboard action verifies whether it actually succeeded before taking the next step, prevent duplicate irreversible actions (such as sending WhatsApp `"hi"` 2–3 times), and persist redacted JSONL trace logs + before/after frame metadata locally so post-mortem debugging works.

**Architecture:** Replace blind multi-command guessing in `SkydiveCursorAgent` with a strict `Observe → Single Act → Verify Outcome → Decide` transaction loop. Compute deterministic post-action evidence (`local_roi_delta`, `global_delta`, `window_changed`, `uia_added`/`uia_removed`), draw a subtle cyan change-highlight box on the next VLM frame, enforce an idempotency lock over committed `type!` / `enter` / `send` actions backed by a pinned `COMMITTED EFFECTS` header (never evicted by the 6-step window), gate `type!` / Send actions with an Expert side-by-side/cropped commit check, and persist secret-redacted rotating JSONL logs to `<paradox_dir>/logs/`.

**Tech Stack:** Rust 2021 (`rust-version = "1.78"`), existing workspace crates only (`paradox-platform`, `paradox-node`, `paradox-ui`, `image 0.25`, `tokio`, `serde_json`, `tracing`, `chrono`). **Zero `Cargo.toml` / `Cargo.lock` modifications.**

**Spec:** Root-cause audit from user report (2027-01-01):
- Model cannot tell whether a click succeeded or whether the action's effect completed.
- Blindly emits multiple clicks, changing app state unpredictably so tasks fail.
- In WhatsApp chat, asking to send `"hi"` sends it **2–3 times**.
- Local-first Rust app currently writes **zero** persistent log files (`%APPDATA%\paradox\` contains only `models.vault.json`, `node-profile.vault`, and the release zip).

## Global Constraints

- Zero changes to `Cargo.toml` or `Cargo.lock` (CI enforces `cargo test --workspace --locked`).
- Secrets (`api_key`, `proxy_token_id`, `proxy_token_secret`, passphrases, refresh tokens) MUST NEVER be written to trace logs or session JSONL files.
- Never silently auto-commit duplicate outbound messages (`type!` with Enter, `key enter` right after typing, or clicking a `Send` button twice).
- Preserve all existing public APIs (`SkydiveCursorAgent::run_goal`, `LocalAgent::handle_chat`, `prepare_vlm_frame_rgb`).
- Verification runs via GitHub Actions `build-desktop-rust.yml` (`windows-latest` + `ubuntu-latest`) because `cargo` is not installed locally or on InstaBox.

## Review Focus

- **Blinking caret / clock tick false positive:** A static screen with a blinking cursor or clock digit must report `NO_EFFECT` for a missed click (global diff > threshold only due to a tiny unrelated region), NOT `VERIFIED_EFFECT`.
- **WhatsApp `"hi"` typed with `press_enter=true` then followed by `key enter` or clicking Send in the same turn:** Multi-command batch splitting MUST halt right after the first committing action (`type!`, `key enter`, or clicking a control named `Send`), preventing double-send inside a single VLM reply.
- **Short message replay after >6 steps:** If `"hi"` was committed on step 2 and the agent inspects UI for 7 more steps, the pinned `COMMITTED EFFECTS` ledger MUST still contain `"hi"` and block a second `type! "hi"`.
- **Non-English / WhatsApp message bubble confirmation:** After a committing `type!` in a chat window, if the Expert visual commit check says `{"sent": true}` (or cannot confirm `"not sent"`), the loop MUST either return `done` immediately or escalate once rather than re-typing `"hi"`.
- **Log file bloat & secret leakage:** Trace log writer MUST rotate/cap file size (max 5 MB per file, keep last 5 files) and redact `Bearer ...`, `AIza...`, `mk-...`, `ws-...`, `key=...` patterns before persisting.

---

## File Structure

- **Modify:** `desktop-rust/crates/paradox-platform/src/delta.rs` — add `ActionDiffReport`, `compute_action_diff_rgb(...)`, and optional `diff_box` highlight overlay inside `prepare_vlm_frame_with_diff_rgb(...)` (single responsibility: pixel diff & VLM frame prep).
- **Modify:** `desktop-rust/crates/paradox-platform/src/lib.rs` — re-export `ActionDiffReport`, `compute_action_diff_rgb`, `prepare_vlm_frame_with_diff_rgb`.
- **Create:** `desktop-rust/crates/paradox-node/src/agent/action_guard.rs` — pure, deterministic state machine for:
  - `ActionVerdict` (`VerifiedWindow`, `VerifiedLocal`, `VerifiedUiDiff`, `VerifiedGlobal`, `NoEffect`)
  - `CommittedEffect` & `IdempotencyLedger` (hard-blocks duplicate `type!`, `enter` after `type!`, and repeated `Send` clicks; detects committing actions in a batch)
  - `diff_ui_elements(before, after)` returning concise `added` / `removed` names
  - `verify_action_outcome(...)` combining pixel ROI diff, window change, and UI diff
- **Create:** `desktop-rust/crates/paradox-node/src/agent/trace_log.rs` — rotating, secret-redacted JSONL trace writer (`<paradox_dir>/logs/paradox-YYYY-MM-DD.jsonl`) recording turns, VLM prompts/replies (truncated), verdicts, blocked duplicates, and UI errors.
- **Modify:** `desktop-rust/crates/paradox-node/src/agent/mod.rs` — export `action_guard` and `trace_log`; attach `Arc<TraceLogger>` to `LocalAgent` to persist every chat turn, route decision, volume/media call, Forge event, and Skydive summary.
- **Modify:** `desktop-rust/crates/paradox-node/src/agent/skydive.rs` — integrate `IdempotencyLedger`, strict 1-action execution for clicks/commits (halts batch immediately after any `click` or committing action), `compute_action_diff_rgb`, `prepare_vlm_frame_with_diff_rgb` change highlight box, explicit `LAST ACTION VERDICT` + pinned `COMMITTED EFFECTS` prompt headers, and Expert post-commit verification for `type!` / `Send`.
- **Modify:** `desktop-rust/crates/paradox-ui/src/worker.rs` — surface blocked-duplicate warnings in `AgentProgress` and flush `TraceLogger` path on startup (`Info` event showing exact log path).
- **Modify:** `desktop-rust/crates/paradox-ui/src/app.rs` — add an `"Open Logs"` button in `Deck` (or `Security`) next to `Clear` so the user can open `%APPDATA%\paradox\logs` in one click.

---

### Task 1: Local ROI Action Diff & Change-Highlight Frame Prep (`paradox-platform`)

**Files:**
- Modify: `desktop-rust/crates/paradox-platform/src/delta.rs`
- Modify: `desktop-rust/crates/paradox-platform/src/lib.rs`

**Interfaces:**
- Produces:
  - `pub struct ActionDiffReport { pub global_changed_ratio: f64, pub local_roi_ratio: Option<f64>, pub changed_bbox_norm: Option<[i32; 4]> }`
  - `pub fn compute_action_diff_rgb(width: u32, height: u32, before_rgb: &[u8], after_rgb: &[u8], click_norm: Option<(i64, i64)>, roi_radius_norm: i64) -> ActionDiffReport`
  - `pub fn prepare_vlm_frame_with_diff_rgb(width: u32, height: u32, rgb: &[u8], elems: &[UiElementInfo], diff_box_norm: Option<[i32; 4]>, max_w: u32, max_h: u32, quality: u8) -> Result<(Vec<u8>, u32, u32), PlatformError>`
  - Keeps `prepare_vlm_frame_rgb(...)` delegating with `diff_box_norm = None`.

- [ ] **Step 1: Write failing unit tests in `delta.rs`**
  - `action_diff_distinguishes_local_hit_from_distant_blink`:
    - 200×200 blank before frame.
    - Case A: modify a tiny 2×2 patch at `(190,10)` (simulating clock/cursor blink) while `click_norm = Some((500, 500))` → assert `local_roi_ratio == Some(0.0)` and `global_changed_ratio < 0.005`.
    - Case B: modify a 30×30 patch centered at `(100,100)` (`click_norm = Some((500, 500))`) → assert `local_roi_ratio.unwrap() > 0.1` and `changed_bbox_norm.is_some()`.
  - `prepare_vlm_frame_with_diff_draws_change_box`: assert output JPEG differs when `diff_box_norm = Some([200, 200, 400, 400])` vs `None`.

- [ ] **Step 2: Implement `ActionDiffReport`, `compute_action_diff_rgb`, and `prepare_vlm_frame_with_diff_rgb` in `delta.rs`**
  - Sample on a coarse stride (≤10k samples for global diff; dense stride inside the `click_norm ± roi_radius_norm` square for `local_roi_ratio`), compute normalized bounding box of pixels with `|ΔR|+|ΔG|+|ΔB| > 45`, and draw a 2 px bright cyan outline (`[0, 229, 255]`) for `diff_box_norm` after SoM boxes.
  - Export all three symbols from `paradox-platform/src/lib.rs`.

- [ ] **Step 3: Verify via CI (`cargo test -p paradox-platform --locked`)**
  - Expected: both new tests PASS on `windows-latest` and `ubuntu-latest`.

- [ ] **Step 4: Commit Task 1**
  - `git add desktop-rust/crates/paradox-platform/ && git commit -m "feat(platform): add local ROI action diff and change-box overlay"`

---

### Task 2: Deterministic Action Verdict & Idempotency Guard (`action_guard.rs`)

**Files:**
- Create: `desktop-rust/crates/paradox-node/src/agent/action_guard.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/mod.rs` (add `pub mod action_guard;`)

**Interfaces:**
- Consumes: `paradox_platform::{ActionDiffReport, UiElementInfo}`
- Produces:
  - `#[derive(Debug, Clone, PartialEq, Eq)] pub enum ActionVerdict { VerifiedWindow { from: String, to: String }, VerifiedLocal { roi_pct: u32 }, VerifiedUiDiff { added: Vec<String>, removed: Vec<String> }, VerifiedGlobal { pct: u32 }, NoEffect { reason: String } }`
  - `impl ActionVerdict { pub fn succeeded(&self) -> bool; pub fn summary(&self) -> String }`
  - `pub fn is_committing_action(tool: &str, args: &Value, click_label: Option<&str>) -> bool` (true for `TYPE_TEXT` with `press_enter=true`, `PRESS_KEY` with `enter`/`return`/`ctrl+enter`, or click targeting label containing `"send"` / `"submit"` / `"post"`)
  - `pub fn normalize_commit_text(text: &str) -> String`
  - `pub struct IdempotencyLedger`:
    - `pub fn new() -> Self`
    - `pub fn check_before_exec(&self, tool: &str, args: &Value, click_label: Option<&str>, expert_override: bool) -> Result<(), String>`
    - `pub fn record_executed(&mut self, step_idx: usize, tool: &str, args: &Value, click_label: Option<&str>)`
    - `pub fn render_pinned_summary(&self) -> String`
    - `pub fn has_committed_text(&self, text: &str) -> bool`
  - `pub fn verify_action_outcome(before_win: &str, after_win: &str, before_elems: &[UiElementInfo], after_elems: &[UiElementInfo], diff: &ActionDiffReport, was_click: bool) -> ActionVerdict`

- [ ] **Step 1: Write failing unit tests in `action_guard.rs`**
  - `blocks_duplicate_whatsapp_hi_even_after_ten_steps`: record `TYPE_TEXT {"text":"hi","press_enter":true}` at step 1 → assert `check_before_exec` returns `Err` for step 11 `TYPE_TEXT {"text":"Hi!","press_enter":true}`, `Err` for `PRESS_KEY {"key":"enter"}` immediately after typing, and `Err` for clicking `"Send"` right after `type! "hi"` (unless `expert_override == true`).
  - `allows_different_text_after_confirmation`: record `type! "hi"` → assert `type! "how are you"` is allowed once no pending unverified commit exists.
  - `verdict_rejects_distant_blink_as_no_effect`: `was_click = true`, `local_roi_ratio = Some(0.0)`, `global_changed_ratio = 0.002`, same window, empty UI diff → assert `!verdict.succeeded()` (`NoEffect`).
  - `verdict_accepts_window_change_and_ui_diff`: verify `VerifiedWindow` and `VerifiedUiDiff { added, removed }` trigger `succeeded() == true`.
  - `render_pinned_summary_never_drops_early_commits`: assert step 1 `"hi"` still appears in `render_pinned_summary()`.

- [ ] **Step 2: Implement `action_guard.rs`**
  - Require `local_roi_ratio >= 0.008` (0.8%) for click `VerifiedLocal`, OR `before_win != after_win` for `VerifiedWindow`, OR non-empty `added`/`removed` UIA element names for `VerifiedUiDiff`, OR (for non-click actions) `global_changed_ratio >= 0.006` for `VerifiedGlobal`. Otherwise emit `NoEffect` with exact reason (`"local ROI 0.0% changed, same window, no new UI controls"`).
  - Track `last_commit_step`, `committed_texts: Vec<(usize, String)>`, `last_text_typed_step: Option<usize>`, and `send_clicks: usize`. Note: `normalize_commit_text` lowercases and trims trailing whitespace/punctuation (`!`, `.`, `,`) so `"hi"` and `"Hi!"` deduplicate cleanly.

- [ ] **Step 3: Export `pub mod action_guard;` in `agent/mod.rs`**

- [ ] **Step 4: Commit Task 2**
  - `git add desktop-rust/crates/paradox-node/src/agent/action_guard.rs desktop-rust/crates/paradox-node/src/agent/mod.rs && git commit -m "feat(agent): add deterministic action verdict and idempotency ledger"`

---

### Task 3: Secret-Redacted Rotating JSONL Trace Logger (`trace_log.rs`)

**Files:**
- Create: `desktop-rust/crates/paradox-node/src/agent/trace_log.rs`
- Modify: `desktop-rust/crates/paradox-node/src/agent/mod.rs`

**Interfaces:**
- Produces:
  - `pub fn redact_secrets(raw: &str) -> String`
  - `pub fn default_log_dir() -> PathBuf` (`<vault_parent>/logs`, matching `%APPDATA%\paradox\logs` on Windows and `~/.local/share/paradox/logs` on Linux)
  - `pub struct TraceLogger`:
    - `pub fn new(dir: PathBuf) -> Self`
    - `pub fn log_dir(&self) -> &Path`
    - `pub fn record(&self, event: &str, data: Value)` (appends one UTF-8 JSON line with RFC3339 timestamp, rotates when file > `5 * 1024 * 1024` bytes, prunes beyond 5 files, redacts all string values via `redact_secrets`)

- [ ] **Step 1: Write failing unit tests in `trace_log.rs`**
  - `redact_secrets_strips_api_keys_and_bearer_tokens`: assert `Bearer sk-abc123`, `AIzaSySecret123456`, `mk-secret999`, `ws-secret888`, and `key=mysecret` are all replaced with `[REDACTED]`.
  - `trace_logger_writes_valid_jsonl_and_redacts`: write 2 events to a temp dir, read back lines, parse each with `serde_json::from_str`, assert timestamp + event + redacted payload.

- [ ] **Step 2: Implement `trace_log.rs`**
  - Use `chrono::Utc::now().to_rfc3339()` (already in `paradox-node/Cargo.toml`). Fail silently on disk I/O errors so logging never crashes the agent.

- [ ] **Step 3: Wire `Arc<TraceLogger>` into `LocalAgent`**
  - Add `logger: Arc<TraceLogger>` field (initialized to `TraceLogger::new(default_log_dir())` in `LocalAgent::new` so existing caller signatures don't break, plus `pub fn with_logger(self, logger: Arc<TraceLogger>) -> Self` and `pub fn logger(&self) -> &Arc<TraceLogger>`).
  - Record `"chat_turn"`, `"route"`, `"volume"`, `"media"`, `"forge"`, `"chat_reply"`, `"hallucination_blocked"`, and `"skydive_finish"` events.

- [ ] **Step 4: Commit Task 3**
  - `git add desktop-rust/crates/paradox-node/src/agent/trace_log.rs desktop-rust/crates/paradox-node/src/agent/mod.rs && git commit -m "feat(agent): add rotating secret-redacted JSONL trace logger"`

---

### Task 4: Upgrade `SkydiveCursorAgent` to `Observe → Single Act → Verify → Decide` (`skydive.rs`)

**Files:**
- Modify: `desktop-rust/crates/paradox-node/src/agent/skydive.rs`

**Interfaces:**
- Consumes: `ActionDiffReport`, `compute_action_diff_rgb`, `prepare_vlm_frame_with_diff_rgb`, `ActionVerdict`, `IdempotencyLedger`, `is_committing_action`, `verify_action_outcome`, `TraceLogger`
- Updates:
  - `StepRecord` gains `pub verdict: String` and `pub roi_pct: Option<u32>`.
  - Adds `pub fn with_logger(self, logger: Arc<TraceLogger>) -> Self`.

- [ ] **Step 1: Write failing unit tests in `skydive.rs`**
  - `skydive_prevents_double_whatsapp_send_in_single_batch_and_across_turns`:
    - Scripted VLM returns:
      - Step 1: `«type! "hi"» «key enter»` (attempts double-send in ONE batch!) → assert `platform.recorded_actions()` presses `enter` ONLY ONCE (batch halted after committing `type!`), and `ledger` blocks `key enter`.
      - Step 2: `«type! "hi"»` (attempts duplicate send!) → assert `IdempotencyLedger` blocks it before touching `platform` and escalates to Expert commit check!
      - Step 3 (Expert commit check): `{"sent": true, "observed": "hi bubble visible"}` → assert loop finishes with `done == true` and ONLY **1** `"hi"` typed total!
  - `skydive_marks_missed_click_no_effect_and_escalates`:
    - Frame only changes a 2×2 corner pixel far from `(500,500)` → assert `StepRecord.verdict` starts with `"NO_EFFECT"` and next step escalates to `VisionTier::Expert` with `NO_EFFECT` warning in prompt.

- [ ] **Step 2: Implement the verified single-action transaction loop in `skydive.rs`**
  - **Batch slicing rule:** Execute `actions` strictly **1 at a time** whenever an action is a `CLICK_SCREEN` / `CLICK_ID` / `CLICK_UI` OR `is_committing_action(...)` is true (only allow chaining `DRAW_PATH` / `DRAG_MOUSE` strokes, or `click` + non-Enter `type` when explicitly non-committing — simplest and safest: **halt loop immediately after executing the first click, launch, focus, or committing action** so the model always sees its true effect before acting again!).
  - **Pre-action guard:** Call `ledger.check_before_exec(...)` before every action. On block, emit `TraceLogger` event `"action_blocked"`, emit progress `"Blocked duplicate: ..."`, and immediately run an **Expert commit check** (`verify_commit_on_screen`) asking `{"sent": true/false, "observed": "...", "missing": "..."}`. If `sent == true`, return `done: true` immediately without touching the keyboard or mouse! Only set `expert_override = true` for the next turn if Expert explicitly confirms `sent == false`!
  - **Post-action verification:** Pass `before_rgb`, `after_rgb`, `last_click_norm`, `before_win`, `after_win`, `before_elems`, `after_elems` into `compute_action_diff_rgb` + `verify_action_outcome`. Store `verdict.summary()` in `StepRecord` and emit it in `on_progress` (e.g. `Step 1/16: click_id [9] "Apple Music" — VERIFIED_WINDOW (Paint → Apple Music) (1120 ms) [UIA: 28]`).
  - **Prompt upgrades:**
    - Add pinned `COMMITTED EFFECTS (DO NOT REPEAT): ...` section from `ledger.render_pinned_summary()` above `Done so far`.
    - Change instruction from `1-4 PARADOX-RIL commands` to **`Reply with EXACTLY 1 action per turn (multiple strokes allowed only for «draw»/«drag»). Never press Enter or click Send again after «type!».`**
    - Include `LAST ACTION DIFF` box highlighted in cyan via `prepare_vlm_frame_with_diff_rgb(...)`.
  - **Auto-verify after `type!`:** Right after a committing `type!` settles, call Expert once with the cropped/full frame (`Did "<text>" visibly appear as sent in the chat/input? JSON: {"sent": true/false, "observed": "..."}`). If `sent == true`, return `done: true` right away instead of taking extra steps!

- [ ] **Step 3: Log every step (`step_idx`, `tier`, `raw_reply`, `executed`, `verdict`, `roi_pct`, `global_pct`, `uia_count`, `active_win`, `latency_ms`) to `TraceLogger`.**

- [ ] **Step 4: Commit Task 4**
  - `git add desktop-rust/crates/paradox-node/src/agent/skydive.rs && git commit -m "feat(skydive): single-act verify loop, ROI diff, commit check & duplicate-send lock"`

---

### Task 5: Surface Log Path & One-Click `"Open Logs"` in Desktop UI (`paradox-ui`)

**Files:**
- Modify: `desktop-rust/crates/paradox-ui/src/worker.rs`
- Modify: `desktop-rust/crates/paradox-ui/src/app.rs`

**Interfaces:**
- Consumes: `paradox_node::agent::trace_log::default_log_dir`
- Adds: `UiCommand::OpenLogsFolder` opening `default_log_dir()` natively via `platform.open_app(...)` (creating dir if missing).

- [ ] **Step 1: Wire `UiCommand::OpenLogsFolder` in `worker.rs`**
  - Ensure `default_log_dir()` is created and opened cleanly with `local_platform.open_app(&dir.to_string_lossy())`.
  - On worker startup, emit `UiEvent::Info(format!("Trace logs: {}", default_log_dir().display()))`.

- [ ] **Step 2: Add `"Logs"` button next to `"Clear"` in `app.rs` `Activity` header**
  - Add headless unit test checking `default_log_dir()` ends with `logs`.

- [ ] **Step 3: Commit Task 5**
  - `git add desktop-rust/crates/paradox-ui/ && git commit -m "feat(ui): surface persistent trace log path and Open Logs button"`

---

### Task 6: Full Cross-Platform CI Verification & Walkthrough Update

- [ ] **Step 1: Push all commits to `origin/main` (NEVER commit `intabox.txt`, `.env`, `.env2`).**
- [ ] **Step 2: Watch GitHub Actions `build-desktop-rust.yml` until BOTH `windows-latest` and `ubuntu-latest` pass `cargo test --workspace --locked`, release builds, and artifact uploads.**
- [ ] **Step 3: If any compile/test failure occurs, fix cleanly, push, and re-watch until 100% green.**
- [ ] **Step 4: Update `walkthrough.md` with the final commit SHA, green CI run ID, artifact link, and `%APPDATA%\paradox\logs` location.**

---

## Self-Review Check
- **Spec coverage:** Action success verification (Tasks 1, 2, 4), multi-click blind state mutation (Task 4 single-act halting + ROI diff highlight), WhatsApp duplicate `"hi"` 2–3× sends (Tasks 2 & 4 `IdempotencyLedger` + batch halt + pinned ledger + post-`type!` Expert commit check), and post-mortem log availability (Tasks 3 & 5).
- **Type consistency:** `ActionDiffReport`, `compute_action_diff_rgb`, `prepare_vlm_frame_with_diff_rgb`, `ActionVerdict`, `IdempotencyLedger`, `TraceLogger`, `default_log_dir` match verbatim across Tasks 1–5.
- **Zero lockfile drift:** Uses only crates already present in `desktop-rust/Cargo.lock`.

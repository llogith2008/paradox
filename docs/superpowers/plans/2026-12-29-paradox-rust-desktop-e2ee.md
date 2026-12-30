# PARADOX Rust Desktop & Encrypted Node Bridge — Implementation Plan

> **For agentic workers:** Implemented via clean parallel subagents (`invoke_subagent`) coordinated by the lead engineer, with strict TDD, spec conformance, cross-language interop verification, and live model API evals.

**Goal:** Deliver a working, tested, pure-Rust Windows+Linux desktop companion (`paradox-ui` + `paradox-node`) linked to PARADOX on this VM via owner login (Argon2id + optional TOTP), per-device Ed25519 pairing, and X25519 + ChaCha20-Poly1305 E2EE (`pnp/1`).

**Architecture:** Python FastAPI backend (`auth.py`, `node_crypto.py`, `node_bridge.py`, `routers/auth.py`, `routers/node.py`, `tools/node_tools.py`) paired with a 5-crate Rust workspace (`paradox-proto`, `paradox-crypto`, `paradox-platform`, `paradox-node`, `paradox-ui`) under `desktop-rust/`, verified by unit, integration, cross-language crypto, security, Wine 10.0, and live LLM API eval suites.

**Tech Stack:** Python 3.12 / FastAPI / SQLite / `argon2-cffi` / `cryptography` / `pyotp` / `websockets`; Rust 1.99.0 / `tokio` / `tokio-tungstenite` / `ed25519-dalek` / `x25519-dalek` / `chacha20poly1305` / `hkdf` / `sha2` / `argon2` / `zeroize` / `xcap` / `x11rb` / `windows-sys` / `eframe`+`egui`.

**Spec:** [2026-12-29-paradox-rust-desktop-e2ee-design.md](file:///data/workspace/Logith_P/projects/paradox/docs/superpowers/specs/2026-12-29-paradox-rust-desktop-e2ee-design.md)

## Global Constraints
- `pnp/1` frame header is exactly 13 bytes (`[ver=1][dir][kind][seq_u64_be][flags_u16_be]`), used verbatim as ChaCha20-Poly1305 AAD; nonce is `[0, 0, 0, dir] || seq_u64_be` (12 bytes).
- Domain separators: `b"PARADOX-PNP-V1-C2S\x00"`, `b"PARADOX-PNP-V1-S2C\x00"`, `b"PARADOX-PNP-V1-KEYS\x00"`.
- Zero plaintext passwords, API keys, private keys, or tokens in logs, git, or `memory.db`; keyfiles use `0600` on Unix.
- Non-loopback `/ws/node` connections must use `wss://` (client rejects plain `ws://` for non-loopback hosts).
- Never modify permissions on `/`, `/etc`, `/usr`, or UID `1000`.
- All existing PARADOX tests and `evals.run_evals` (`52/52`) must remain passing.

## Review Focus
1. **Expired/replayed `ClientHello` or reused nonce** → server rejects before completing handshake.
2. **All-zero X25519 shared secret or wrong pinned server Ed25519 key** → hard abort on handshake (`ServerKeyMismatch`).
3. **Refresh token reuse after rotation** → revokes entire `auth_sessions` row and logs `refresh_reuse_detected`.
4. **`SafetyProbe` `block` payload vs `confirm` payload** → `block` never leaves VM; `confirm` sets `requires_approval: true` and honors `denied_by_user`.
5. **Path traversal / `.env` / private key reads in `paradox-platform` file tools** → canonicalized check rejects escapes and secret files.

---

### Task 1 (Lead): Dependencies, Toolchain & Baseline Snapshot
- Install `argon2-cffi`, `cryptography`, `pyotp` in `.venv` and update `requirements.txt`.
- Check availability of `x86_64-pc-windows-gnu` rustup target and `mingw-w64` (read-only check first; report cleanly if unavailable without privileged changes if blocked).
- Record baseline `pytest` & `evals.run_evals` health.

### Task 2 (Subagent A — Python Backend): Auth, `pnp/1` Crypto, Node Bridge & Tools
- Create `paradox/server/auth.py` (`AuthStore`, Argon2id, encrypted TOTP, Ed25519 `p1.*` tokens, rotating refresh tokens + reuse detection, IP rate limiter, `auth_audit_log`, `paired_devices`).
- Create `paradox/server/node_crypto.py` (`HostIdentity`, `ServerHandshake`, `ClientHandshake` helper for tests, `SessionCipher` ChaCha20-Poly1305, `encode_frame` / `decode_frame`, `encode_delta_payload` / `decode_delta_payload`, nonce replay cache).
- Create `paradox/server/node_bridge.py` (`NodeBridgeManager` with session registry, RPC futures, `SafetyProbe` pre-check, frame-delta forwarding into `DuplexRuntime`, `barge_in` `<150 ms`).
- Create `paradox/server/routers/auth.py` and `paradox/server/routers/node.py`.
- Create `paradox/tools/node_tools.py` and wire optional local-target delegation in `paradox/tools/vision_tools.py`, `paradox/tools/__init__.py`, and `paradox/server/app.py`.
- Write `tests/test_auth_and_devices.py`, `tests/test_node_crypto_pnp1.py`, `tests/test_node_bridge_and_tools.py` (including deterministic vector generator `desktop-rust/test_vectors/pnp1_vectors.json`).

### Task 3 (Subagent B — Rust Core): `paradox-proto` & `paradox-crypto`
- Create `desktop-rust/Cargo.toml` workspace manifest.
- Create `desktop-rust/crates/paradox-proto` (`ClientHello`, `ServerHello`, `NodeMessage`, `FrameDeltaMeta`, `RpcRequest`, `RpcResponse`, `FrameHeader`, delta codec, `ril` parser matching `paradox/planner/ril.py`).
- Create `desktop-rust/crates/paradox-crypto` (`DeviceIdentity`, `ClientHandshake`, `ServerHandshake`, `SessionCipher` with strict replay guard & zeroize, `Vault` Argon2id + ChaCha20-Poly1305 `0600` file + optional `keyring`).
- Verify `cargo test -p paradox-proto -p paradox-crypto` including verification against `desktop-rust/test_vectors/pnp1_vectors.json`.

### Task 4 (Subagent C — Rust Platform): `paradox-platform` (Linux + Windows + Mock)
- Create `desktop-rust/crates/paradox-platform` with `PlatformBackend` trait, `TileDeltaTracker` (dHash + 16×16 tile diff + JPEG ROI crop), safe path validator (canonicalize + deny `.env`/`.key`/etc.).
- Linux impl: `xcap` capture (with clean headless error handling) + `x11rb` XTest input + `xdotool` fallback + `sh -c` runner + clipboard.
- Windows impl (`#[cfg(target_os = "windows")]`): `xcap` capture + `windows-sys` `SendInput` (normalized abs coords + `KEYEVENTF_UNICODE`) + PowerShell runner + Win32 clipboard.
- `MockPlatform` for deterministic testing and Wine headless verification.
- Verify `cargo test -p paradox-platform`.

### Task 5 (Subagent D — Rust Node + UI + CI): `paradox-node`, `paradox-ui` & GitHub Actions
- Create `desktop-rust/crates/paradox-node` (`NodeClient`, TLS enforcement for non-loopback, REST auth/pair client, reconnect/backoff, heartbeat, delta stream loop, `ApprovalCallback`, `Esc×2` detector/cancel, CLI `self-test` & `connect`).
- Create `desktop-rust/crates/paradox-ui` (`eframe`/`egui` app: Login/Bootstrap/TOTP, Server Fingerprint Pinning, Control Deck with E2EE lock badge + Target Toggle + Live Share + Prompt + `STOP / Esc×2`, Devices & Revoke view, Approval Modal).
- Create `desktop-rust/.github/workflows/build.yml` (`ubuntu-latest` + `windows-latest` MSVC artifacts).
- Verify `cargo test --workspace` and live Rust ↔ Python FastAPI `/ws/node` integration test.

### Task 6 (Subagent E — Security Review & Eval Suites)
- Write `evals/e2ee_bridge_eval.py`: live security & latency probes (MITM key swap, replayed hello, replayed binary frame, tampered AAD/ciphertext, forged token, non-loopback `ws://` rejection, plaintext secret scan, barge-in latency).
- Write `evals/model_api_eval.py`: live probes across `gemini`, `nvidia`, and `antigravity` providers measuring availability, latency/TTFT, PARADOX-RIL parse accuracy across 10 stratified GUI tasks, safety refusal/compliance, and fallback behavior; outputs `evals/latest_model_api_eval.json`.
- Audit entire diff for OWASP / crypto / secret hygiene issues.

### Task 7 (Lead): Final Verification, Builds, Wine Smoke Test & Cleanup
- Build `cargo build --workspace --release`.
- Attempt Windows `x86_64-pc-windows-gnu` build (if `mingw-w64` available) and run `wine ... self-test` under Wine 10.0.
- Run full `pytest`, `python -m evals.run_evals`, `python -m evals.e2ee_bridge_eval`, `python -m evals.model_api_eval`, `cargo test --workspace`, and live smoke test.
- Fix any failures and report verified results accurately.

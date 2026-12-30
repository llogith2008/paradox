# PARADOX Rust Desktop & Encrypted Node Bridge — Design Specification

**Date:** 2026-12-29
**Status:** Approved for implementation (self-reviewed)
**Scope:** Cross-platform full-Rust desktop companion (`Windows` + `Linux`) with owner login, per-device Ed25519 pairing, X25519 + ChaCha20-Poly1305 E2EE WebSocket bridge, OS-level computer control, Skydive-style delta streaming, `SafetyProbe` approval gates, `Esc×2` barge-in, Wine 10.0 Windows smoke tests, and live model API evaluations.

---

## 1. Goals & Non-Goals

### Goals
1. **Full-Rust desktop application** (`eframe`/`egui` + `tokio`) targeting **Linux** and **Windows** with zero WebKitGTK/Node/Electron dependency.
2. **Self-hosted owner login (Option 1):** Argon2id password auth + optional TOTP 2FA + short-lived Ed25519-signed access tokens (15 min) + rotating refresh tokens (7 days) with reuse detection + rate limiting + audit log.
3. **Device pairing & encryption:** Each installed desktop app generates an Ed25519 identity keypair, pairs via an authenticated owner session, stores secrets in the OS keychain (with Argon2id + ChaCha20-Poly1305 `0600` encrypted file fallback), and connects over `/ws/node` using **TLS (`wss://`) + mutual Ed25519-authenticated X25519 + HKDF-SHA256 + ChaCha20-Poly1305 AEAD (`pnp/1`)** with monotonic sequence numbers.
4. **Full desktop computer access (sanctioned OS APIs):** Screen capture + tile-delta streaming, mouse/keyboard input, window/app launch, clipboard, safe file operations, shell execution — routed seamlessly between **`cloud` (this VM)** and **`local` (your paired PC)**.
5. **Human-in-the-loop safety:** Pre-execution `SafetyProbe` classifies every action (`allow` / `confirm` / `block`). Blocked payloads never leave the VM; `confirm` actions trigger a native Allow/Deny dialog on the Rust app; global `Esc×2` / Stop cancels queued work in `<150 ms`.
6. **Senior-engineer verification:** Unit + integration tests in both Python and Rust, cross-language crypto interop tests (Python ↔ Rust), security tests (replay, tamper, MITM, revocation, rate-limit, secret scan), Linux native build + live `/ws/node` test, Windows cross-build + Wine 10.0 smoke test (if `mingw-w64` available; plus GitHub Actions CI for Linux & Windows release artifacts), and live model API evaluations across configured providers (`gemini`, `nvidia`, `antigravity`).

### Non-Goals
- Multi-user RBAC / tenant billing (Option 1 is single-owner).
- Bypassing OS security boundaries, UAC, Wayland portals, or macOS TCC.
- Self-hosted B300 FlashCUA GPU kernels (covered separately in `SKYDIVE_FLASHCUA_RESEARCH_AND_BLUEPRINT.md`).

### Security Boundary Statement
Traffic between the Rust desktop app and the PARADOX VM is E2EE (`pnp/1`) inside TLS (`wss://`), so intermediaries/tunnels cannot read frames, commands, or inputs. Because the VM hosts the planner and model router, frames decrypt in VM memory **only** when forwarded to the user's configured LLM API (`Gemini` / `NVIDIA` / `Antigravity CLI`). Raw frames, passwords, private keys, and tokens are never logged in plaintext or persisted to `memory.db`.

---

## 2. Repository Layout

```text
/data/workspace/Logith_P/projects/paradox/
├── paradox/
│   ├── server/
│   │   ├── auth.py                 # AuthStore (SQLite), Argon2id, TOTP, Ed25519 tokens, refresh rotation, rate limiter
│   │   ├── node_crypto.py          # pnp/1 Python side: Ed25519 host key, X25519 handshake, HKDF-SHA256, ChaCha20-Poly1305 framing
│   │   ├── node_bridge.py          # NodeBridgeManager: active sessions, RPC futures, delta ingest, barge-in, SafetyProbe gating
│   │   ├── routers/
│   │   │   ├── auth.py             # /api/auth/* and /api/devices/* REST routes
│   │   │   └── node.py             # /ws/node encrypted WebSocket + /api/nodes/* status/target routes
│   │   └── app.py                  # Wire auth_store, node_bridge, routers, and dual-auth middleware (preserving localhost/API token compatibility)
│   └── tools/
│       ├── node_tools.py           # NODE_LIST, NODE_USE_TARGET, NODE_SCREENSHOT, NODE_CLICK, NODE_TYPE, NODE_KEY, NODE_OPEN_APP, NODE_RUN_COMMAND, NODE_FILE_*
│       └── vision_tools.py         # Optional delegation to active local node when default target != "cloud"
├── desktop-rust/
│   ├── Cargo.toml                  # Workspace manifest (resolver = "2", edition = "2021")
│   ├── .github/workflows/build.yml # CI workflow building Linux + Windows release binaries
│   └── crates/
│       ├── paradox-proto/          # pnp/1 wire types, binary frame header, RIL parser, RPC schemas
│       ├── paradox-crypto/         # Ed25519, X25519, HKDF-SHA256, ChaCha20-Poly1305, replay guard, Argon2id vault, keyring wrapper
│       ├── paradox-platform/       # Platform trait + Linux (x11rb/XTest + xcap + Wayland portal helper) + Windows (windows-sys SendInput + xcap + UIA) + MockPlatform
│       ├── paradox-node/           # Tokio WSS client, handshake, encrypted RPC loop, delta streaming, approval hook, Esc×2 hotkey, CLI/self-test mode
│       └── paradox-ui/             # eframe/egui app: Login, TOTP, Pairing, Server Fingerprint Pin, Device Manager, Target Switcher, Floating Status Orb, Approval Modal
├── evals/
│   ├── model_api_eval.py           # Live provider eval: Gemini, NVIDIA, Antigravity (RIL syntax, latency/TTFT, accuracy, fallback)
│   └── e2ee_bridge_eval.py         # Cross-language security & latency eval (auth, replay, tamper, MITM, barge-in ms)
└── tests/
    ├── test_auth_and_devices.py
    ├── test_node_crypto_pnp1.py
    └── test_node_bridge_and_tools.py
```

---

## 3. Authentication & Device Pairing (`paradox/server/auth.py`)

### SQLite Schema (dedicated tables in `DATA_DIR/memory.db`)
- `owner_account`: `id` (`1`, singleton check), `username`, `password_hash` (Argon2id), `totp_secret_enc` (ChaCha20-Poly1305 under `DATA_DIR/auth_master.key` `0600`), `totp_enabled` (`0|1`), `created_at`, `updated_at`.
- `auth_sessions`: `session_id` (UUID PK), `username`, `refresh_hash` (SHA-256 hex of opaque 32-byte token), `device_label`, `client_ip`, `created_at`, `expires_at`, `revoked_at`.
- `paired_devices`: `device_id` (UUID PK), `device_name`, `os`, `arch`, `ed25519_pub_b64` (UNIQUE), `capabilities_json`, `created_at`, `last_seen_at`, `revoked_at`.
- `auth_audit_log`: `id`, `event`, `actor`, `detail`, `client_ip`, `timestamp`.

### Keys Stored on VM (`DATA_DIR`, mode `0600`)
- `auth_master.key` — 32 random bytes for encrypting TOTP secrets at rest.
- `node_host_ed25519.key` — 32-byte raw Ed25519 seed identifying this PARADOX VM to desktop clients.

### REST Endpoints (`/api/auth/*`, `/api/devices/*`)
- `GET /api/auth/server-key` (public): `{protocol, server_ed25519_pub_b64, fingerprint, bootstrapped, totp_enabled}`.
- `POST /api/auth/bootstrap` (public **only while `owner_account` is empty**; `409` thereafter): `{username, password}` (`len >= 12`). Optional: bootstrap requires either loopback OR `PARADOX_API_TOKEN` so an unauthenticated remote attacker cannot race first-run setup!
- `POST /api/auth/login` (public, rate-limited 5 req / 60s per IP): `{username, password, totp_code?, device_label?}` → `{access_token, refresh_token, expires_in: 900, username, totp_enabled}`.
- `POST /api/auth/refresh` (public, rotated): `{refresh_token}` → rotates `refresh_hash` and returns new `{access_token, refresh_token, expires_in}`. Reusing an already-rotated or unknown refresh token revokes the entire session and logs `refresh_reuse_detected`.
- `POST /api/auth/logout` (auth): revokes current session.
- `POST /api/auth/totp/setup` (auth): generates secret + `otpauth://` URI (stored encrypted, disabled until verified).
- `POST /api/auth/totp/enable` (auth): verifies 6-digit TOTP code (`valid_window=1`), enables 2FA.
- `POST /api/auth/totp/disable` (auth): requires valid password + current TOTP code.
- `POST /api/devices/pair` (auth): `{device_name, os, arch, ed25519_pub_b64, capabilities}` → validates 32-byte Ed25519 key, stores device, returns `{device_id, server_ed25519_pub_b64, fingerprint, ws_path: "/ws/node"}`.
- `GET /api/devices` (auth): lists paired devices (public key + fingerprint + status, never secrets).
- `POST /api/devices/{device_id}/revoke` (auth): marks `revoked_at`, disconnects active `/ws/node` session immediately.

### Token Format
- Access token: `p1.<b64url(json)>.<b64url(ed25519_sig)>`, signed by `node_host_ed25519.key`.
- Claims: `{"sub": username, "sid": session_id, "typ": "access", "iat": unix_s, "exp": unix_s + 900}`.
- Verification checks signature, `typ == "access"`, `exp > now`, and session not revoked in `auth_sessions`.

### Compatibility with Existing PARADOX Auth
- `auth_middleware` accepts:
  1. Valid `p1.*` Bearer token (or `paradox_access` HttpOnly cookie), OR
  2. Existing `PARADOX_API_TOKEN` Bearer token (if configured), OR
  3. Existing localhost bypass (`PARADOX_AUTH_ALLOW_LOCALHOST=1`) **except** on `/api/auth/logout`, `/api/auth/totp/*`, and `/api/devices/*` which still require a valid bearer token when `owner_account` is bootstrapped (preventing unauthenticated local web pages / CSRF from silently pairing devices!). When `owner_account` is **not** bootstrapped yet, existing tests and local web HUD keep working unchanged.
- `/ws/node` **always** enforces the full `pnp/1` mutual Ed25519 + X25519 handshake regardless of `PARADOX_AUTH_ALLOW_LOCALHOST`.

---

## 4. PARADOX Node Protocol `pnp/1` (E2EE over `/ws/node`)

1. **ClientHello** (JSON text frame):
   - Fields: `type: "client_hello"`, `protocol: "pnp/1"`, `device_id`, `client_x25519_pub` (b64, 32B), `client_nonce` (b64, 32B), `timestamp_ms` (i64), `client_sig` (b64, 64B Ed25519).
   - Signature payload: `b"PARADOX-PNP-V1-C2S\x00" + utf8(device_id) + b"\x00" + client_x25519_pub(32) + client_nonce(32) + be_u64(timestamp_ms)`.
   - Server checks: protocol, `|now_ms - timestamp_ms| <= 60_000`, device exists and unrevoked, nonce unseen (120s cache), signature valid.
2. **ServerHello** (JSON text frame):
   - Fields: `type: "server_hello"`, `protocol: "pnp/1"`, `server_x25519_pub` (b64, 32B), `server_nonce` (b64, 32B), `session_id` (UUID), `server_sig` (b64, 64B Ed25519).
   - Signature payload: `b"PARADOX-PNP-V1-S2C\x00" + utf8(session_id) + b"\x00" + utf8(device_id) + b"\x00" + client_x25519_pub(32) + server_x25519_pub(32) + client_nonce(32) + server_nonce(32)`.
   - Client checks signature against pinned `server_ed25519_pub`. Mismatch aborts immediately.
3. **Key Derivation (HKDF-SHA256):**
   - `shared = X25519(priv, peer_pub)`; reject if all-zero (`0u8; 32`).
   - `salt = SHA256(client_nonce(32) || server_nonce(32))`.
   - `info = b"PARADOX-PNP-V1-KEYS\x00" + utf8(device_id) + b"\x00" + utf8(session_id)`.
   - `okm = HKDF-SHA256(shared, salt, info, 64)`.
   - `c2s_key = okm[0..32]`, `s2c_key = okm[32..64]`.
   - Zeroize `shared`, ephemeral private keys, and `okm` after constructing AEAD ciphers.
4. **Encrypted Binary Envelope (after handshake, ALL messages are WS Binary):**
   - Header (13 bytes, used verbatim as ChaCha20-Poly1305 **AAD**):
     - `[0]`: `version = 0x01`
     - `[1]`: `direction` (`0x01` client→server, `0x02` server→client)
     - `[2]`: `msg_kind` (`0x01` UTF-8 JSON, `0x02` frame delta: `u32_be(meta_len) || meta_json || image_bytes`)
     - `[3..11]`: `seq` (`u64_be`, strictly increasing starting at `1`; receiver requires `seq > last_rx_seq`)
     - `[11..13]`: `flags` (`u16_be`, `0`)
   - Nonce (12 bytes): `[0, 0, 0, direction] || seq_be_u64`.
   - Ciphertext: `ChaCha20-Poly1305.encrypt(key, nonce, plaintext, aad=header)`.
   - Any version/direction mismatch, replay (`seq <= last_rx_seq`), or tag failure aborts the connection (WS close code `4403`).
5. **Encrypted Message Types (`msg_kind = 0x01` JSON):**
   - `node_register` (C→S): `{type, device_name, os, arch, screen_width, screen_height, capabilities, version}`.
   - `node_ready` (S→C): `{type, session_id, heartbeat_ms: 15000, safety_mode: "probe_v1"}`.
   - `rpc_request` (S→C): `{type, req_id, action, args, requires_approval, risk_tier, reason, deadline_ms}`.
   - `rpc_response` (C→S): `{type, req_id, ok, data, error, latency_ms, denied_by_user?}`.
   - `barge_in` (either dir): `{type, reason, timestamp_ms}`.
   - `ping` / `pong`: `{type, timestamp_ms}`.
   - `error`: `{type, code, message}`.
6. **Encrypted Frame Delta (`msg_kind = 0x02`):**
   - `meta_json`: `{seq, width, height, roi_box: [l,t,r,b] | null, dhash, change_ratio, delta_t_ms, full_frame: bool}`.
   - `image_bytes`: JPEG bytes (skipped frames send `0` image bytes or control-only heartbeat).

---

## 5. Desktop Rust Architecture (`desktop-rust/`)

### Crates & Interfaces
- **`paradox-proto`**:
  - Wire structs matching Section 4 verbatim (`ClientHello`, `ServerHello`, `NodeMessage`, `FrameDeltaMeta`, `RpcRequest`, `RpcResponse`).
  - `FrameHeader` (`encode` / `decode` 13-byte header), `encode_delta_payload` / `decode_delta_payload`.
  - `parse_ril_command` & `parse_ril_plan` matching `paradox/planner/ril.py`.
- **`paradox-crypto`**:
  - `DeviceIdentity` (Ed25519 keygen, sign, verify, zeroize on drop).
  - `ClientHandshake` / `ServerHandshake` (for cross-language tests too) implementing exact `pnp/1` transcript + HKDF-SHA256 + `SessionCipher` (`encrypt`, `decrypt` with strict monotonic `seq`).
  - `Vault` (Argon2id + ChaCha20-Poly1305 encrypted JSON file with `0600` perms on Unix + `keyring` primary store with clean fallback).
- **`paradox-platform`**:
  - `PlatformBackend` trait:
    - `info(&self) -> PlatformInfo`
    - `capture_screen(&self) -> Result<CapturedFrame>`
    - `click(&self, x: i32, y: i32, button: MouseButton, double: bool) -> Result<()>`
    - `move_mouse(&self, x: i32, y: i32) -> Result<()>`
    - `scroll(&self, direction: ScrollDir, amount: i32) -> Result<()>`
    - `type_text(&self, text: &str) -> Result<()>`
    - `press_key(&self, chord: &str) -> Result<()>`
    - `open_app(&self, target: &str) -> Result<String>`
    - `run_command(&self, cmd: &str, timeout_ms: u64) -> Result<CommandOutput>`
    - `read_file`, `write_file`, `list_dir` (canonical path checks, blocks `.env`/private keys unless explicitly allowed)
    - `clipboard_get` / `clipboard_set`
  - Implementations:
    - `LinuxPlatform`: `xcap` capture + `x11rb` (XTest) input + `xdotool` fallback + XDG/Wayland detection + `dHash` tile delta compressor (`TileDeltaTracker`).
    - `WindowsPlatform`: `xcap` capture (DXGI/WGC) + `windows-sys` `SendInput` (absolute coords normalized to `0..65535`, Unicode text via `KEYEVENTF_UNICODE`) + PowerShell/cmd runner + Win32 clipboard.
    - `MockPlatform`: deterministic in-memory platform for unit/integration/Wine headless tests.
- **`paradox-node`**:
  - `NodeClient`: connects to `ws://` (loopback only) or `wss://` `/ws/node`, enforces TLS unless loopback, runs `pnp/1` handshake, verifies pinned server fingerprint, registers device, runs concurrent receive loop + heartbeat + optional frame-delta streamer + `barge_in` cancellation token (`tokio_util::sync::CancellationToken`).
  - `ApprovalCallback`: trait invoked when `rpc_request.requires_approval == true`.
  - Global `Esc×2` detection (configurable; `global-hotkey` where supported + UI shortcut fallback).
  - CLI modes for testing/automation:
    - `paradox-node self-test` (runs crypto/proto/vault/platform diagnostics; used in **Wine 10.0** smoke test too!)
    - `paradox-node connect --url ... --device-id ...` (headless daemon mode)
- **`paradox-ui`**:
  - Pure-Rust `eframe`/`egui` desktop app (compact dark HUD, cyan/emerald Skydive-inspired accents, responsive layout):
    1. **Login / First-Run Setup View**: server URL, fingerprint display & pin verification, username/password, optional TOTP code, bootstrap button when server unbootstrapped, TLS warning badge for loopback HTTP.
    2. **Control Deck View**: connection status (E2EE `pnp/1` lock badge + latency ms + FPS + byte-savings %), active target toggle (**This PC** vs **Cloud VM**), Start/Stop Live Screen Share, quick command prompt bar sending requests to PARADOX, live action feed, and big **`STOP / Esc×2`** barge-in button.
    3. **Devices & Security View**: paired devices table, revoke device button, TOTP setup QR/URI helper, logout.
    4. **Approval Modal**: pops front-and-center when `requires_approval == true`, displaying action, risk tier, exact args/command, and **Allow once / Deny** buttons.

---

## 6. Cross-Platform Build & Windows Emulator Strategy

- **Linux native build:** `cargo build --workspace --release` on this VM (`rustc 1.99.0`).
- **Windows cross-build:** Check if `x86_64-pc-windows-gnu` target + `mingw-w64` can be installed cleanly; if yes, build `paradox-node.exe` and `paradox-ui.exe` locally and smoke-test `paradox-node.exe self-test` under **Wine 10.0** (`wine-10.0`). Note transparently any Wine limitation (e.g., WGC/DXGI/credential manager vs real Windows).
- **CI workflow (`desktop-rust/.github/workflows/build.yml`):** Native `ubuntu-latest` + `windows-latest` (`msvc`) builds producing release artifacts.

---

## 7. Verification, Security & Live Model API Eval Plan

1. **Python Unit & Integration Tests (`pytest`):**
   - `test_auth_and_devices.py`: bootstrap lockout (`409` after first owner, remote unauth blocked), Argon2id hash verify, login success/fail, rate limit (`429`), TOTP setup/enable/verify/disable, refresh token rotation & reuse revocation, device pairing & instant revocation, dual-auth compatibility.
   - `test_node_crypto_pnp1.py`: handshake round-trip, transcript tamper rejection, wrong Ed25519 key rejection, expired timestamp rejection, reused nonce rejection, ciphertext bitflip rejection, AAD tamper rejection, replay `seq` rejection, `msg_kind = 0x02` delta payload round-trip.
   - `test_node_bridge_and_tools.py`: `/ws/node` mock device lifecycle, `NODE_*` tool execution, `SafetyProbe` block (never forwarded) vs confirm (`requires_approval=True`) vs denied-by-user handling, `barge_in` cancels pending RPC `<150 ms`, `default_target` routing in `vision_tools`.
   - Regression: existing `pytest` suite and `python -m evals.run_evals` (`52/52`).
2. **Rust Unit & Integration Tests (`cargo test --workspace`):**
   - `paradox-proto`: header bit-exact encode/decode, RIL parsing parity with Python.
   - `paradox-crypto`: Ed25519/X25519/HKDF/AEAD round-trip, replay rejection, vault encrypt/decrypt + wrong-passphrase rejection, **cross-language test vectors shared with Python**.
   - `paradox-platform`: `TileDeltaTracker` static skip & ROI crop, safe path validator, `MockPlatform` RPC dispatch.
   - `paradox-node`: live end-to-end test against an actual local FastAPI `/ws/node` server (login → pair → E2EE handshake → frame delta → click/type RPC → approval deny → `Esc×2` barge-in latency `<150 ms` → device revoke disconnects).
3. **Security Audit (`evals/e2ee_bridge_eval.py`):**
   - Automated probes for: MITM server key swap, replayed `ClientHello`, replayed binary frame, forged access token, plaintext secret grep across repo/logs/SQLite DB, non-loopback `ws://` rejection.
4. **Live Model API Eval (`evals/model_api_eval.py`):**
   - Probes configured providers (`gemini` `gemini-3.1-flash-lite`, `nvidia` `nvidia/nemotron-3.5-super-vl-120b-a12b`, `antigravity` CLI `gemini-helium-low`).
   - Evaluates: availability/latency (TTFT & total ms), **PARADOX-RIL** instruction following & parse accuracy (10 stratified GUI tasks), JSON/safety compliance, error fallback behavior, and writes report to `evals/latest_model_api_eval.json`.

---

## 8. Spec Self-Review Checklist

- [x] **No placeholders / TBDs:** Every crate, module, endpoint, SQLite table, byte offset, nonce layout, and HKDF domain separator is pinned.
- [x] **Internal consistency:** Header length = `1 + 1 + 1 + 8 + 2 = 13` bytes; nonce = `[0, 0, 0, direction] || seq_be_u64` (12 bytes); `c2s_key = okm[0..32]`, `s2c_key = okm[32..64]`.
- [x] **Localhost bootstrap race prevented:** `POST /api/auth/bootstrap` requires loopback or valid `PARADOX_API_TOKEN`, and returns `409` once bootstrapped.
- [x] **Secret hygiene:** `auth_master.key`, `node_host_ed25519.key`, and encrypted fallback vault use `0600`; zero plaintext secrets committed or stored in `memory.db`.
- [x] **Scope discipline:** Clean vertical slice ending with working Linux binary, optional Wine-tested Windows binary, Python E2EE backend, full security/interop tests, and live model API evals.
- [x] **Backward compatibility:** Existing 167 tools, local HUD, `PARADOX_API_TOKEN`, and 39 test files continue working when `owner_account` is unbootstrapped.

# Local-First Rust PARADOX, Two-Brain Engine, Autonomous Policy & Blood Tool Forge Implementation Plan

> **For agentic workers:** Executed natively via `desktop-rust/crates/paradox-node/src/agent/` to preserve `Cargo.lock` compatibility with `cargo test --workspace --locked` across both Windows and Linux CI.

**Goal:** Turn `desktop-rust/` into a standalone, local-first native Rust desktop AI system with the Two-Brain Generalist–Specialist architecture, encrypted frontend model/API configuration, non-intrusive tiered command execution, an optional Cloud VM remote/sleep-relay plugin, and a Blood-powered self-building Tool Forge.

**Architecture:** Place the local AI engine inside `desktop-rust/crates/paradox-node/src/agent/` (`model_vault`, `policy`, `vlm_client`, `router`, `host_router`, `skydive`, `forge/blood`, `forge/mod`, `LocalAgent`). Keep `NodeClient` (InstaBox E2EE `pnp/1` bridge) strictly as an optional toggleable remote plugin for sleep/remote/future-mobile relay, and expose Model Config, Command Policy, Remote Plugin toggle, and Tool Forge inside `paradox-ui` (`egui`).

**Tech Stack:** Rust 1.78+ (`tokio`, `reqwest`, `futures-util`, `serde`, `eframe`/`egui`), `paradox-crypto` (Argon2id + ChaCha20-Poly1305 + `zeroize`), `paradox-platform` (Win32/X11 `SendInput`, `BitBlt`, UIA, `TerminalManager`), `paradox-proto` (PARADOX-RIL), and **Blood** (`anomalyco/blood`, `needs`/`fails`/`provide` effect-checked tool modules with JSON-stdio script fallback when `blood` CLI is absent).

## Global Constraints
- Zero plaintext secrets: all API keys and Modal proxy tokens stored exclusively in `EncryptedVault`, redacted in `Debug`, and `Zeroize`d on `Drop`.
- URL security: `validate_model_url` requires `https://` (`http://` allowed only for loopback), rejects credentials-in-URL, `file://`, and control chars.
- Zero `Cargo.toml` / `Cargo.lock` modifications so `cargo test --workspace --locked` succeeds unchanged.
- Never commit `.env`, `.env2`, or `intabox.txt`.

## Tasks
- [ ] Task 1: PARADOX-RIL parity in `paradox-proto/src/ril.rs` (`click_id`, `dclick_id`, `click_ui`, `focus`, `move`, `drag`, `draw`, `done`, parenthesized coords)
- [ ] Task 2: Encrypted `ModelVaultConfig` in `paradox-node/src/agent/model_vault.rs`
- [ ] Task 3: 3-tier `CommandPolicy` (`AutonomousSafe`, `ConfirmMutating`, `TrustedSession`) in `paradox-node/src/agent/policy.rs`
- [ ] Task 4: Native `HttpVlmClient` + circuit-breaking `TwoBrainRouter` in `paradox-node/src/agent/{vlm_client.rs,router.rs}`
- [ ] Task 5: Role 1 `host_router.rs` + Role 2+3 native Rust `skydive.rs`
- [ ] Task 6: Blood-backed `ToolForge` in `paradox-node/src/agent/forge/{blood.rs,mod.rs}`
- [ ] Task 7: `LocalAgent` facade + local-first `paradox-ui` (`Models` tab, `Forge` tab, `CommandPolicy` selector, optional Cloud VM Remote Plugin toggle)
- [ ] Step 8: Push & verify `windows-latest` + `ubuntu-latest` GitHub Actions CI (`cargo test --workspace --locked` + release binaries)

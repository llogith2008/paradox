# Apple-Grade Fluid UI/UX & Motion Engineering Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Elevate both PARADOX user interfaces — the Web HUD (`paradox/server/static/`) and the native Rust desktop companion (`desktop-rust/crates/paradox-ui/`) — to Apple-caliber fluid interfaces grounded in WWDC *Designing Fluid Interfaces* (2018), *The Details of UI Typography* (2020), and *Principles of Great Design* (2026), while fixing discovered interaction bugs and passing all existing eval and test gates.

**Architecture:** Extract a dependency-free, testable physics and gesture module (`paradox/server/static/fluid.js`) implementing Apple's `damping`/`response` spring model, exponential momentum projection, rubber-banding, pointer-capture velocity tracking, and origin-anchored transitions. Layer translucent materials, scroll-edge masks, optical typography, instant pointer-down feedback, and accessibility media queries across `styles.css`, `index.html`, `aim_trainer.html`, and `app.js`, and mirror the calm graphite palette, optical hierarchy, sentence-case clarity, and damped spring interpolation in Rust (`theme.rs` and `app.rs`).

**Tech Stack:** Vanilla ES2022 JS, CSS Custom Properties + `backdrop-filter`, Pointer Events, `requestAnimationFrame`, Canvas 2D (`devicePixelRatio`), Rust `eframe`/`egui` `0.31`, Node.js (for `fluid.js` verification), `pytest`, `cargo test`.

**Spec:** `/data/workspace/Logith_P/.agy-home/.gemini/config/skills/apple-design/SKILL.md`

## Global Constraints

- Zero new runtime npm/Cargo/pip dependencies; everything runs natively in browser and existing `eframe`/`egui` `0.31`.
- Preserve 100% of existing DOM element IDs, API routes, WebSocket events, keyboard shortcuts, and security controls.
- Keep `evals/metrics.py` gates passing: zero banned AI-slop phrases in `index.html`, zero unescaped `${...}` in `.innerHTML` templates in `app.js`.
- Default spring parameters: `damping = 1.0`, `response = 0.35` (critically damped, no overshoot); reserve `damping = 0.8` strictly for momentum-driven drag/flick releases.
- Animate compositor-friendly properties only (`transform`, `opacity`, subtle material reveal on enter/exit) and never lock out input during transitions.
- Support all three independent accessibility signals on web: `prefers-reduced-motion: reduce`, `prefers-reduced-transparency: reduce`, and `prefers-contrast: more`.
- Typography: system font stack with optical sizing, size-specific tracking (`-0.02em` headings, `0` body, slight positive on small chrome), inverse leading, and tabular numerals on live telemetry.
- Copy: plain, direct sentence-case labels across both web and Rust UIs (no harsh ALL-CAPS chrome except keyboard shortcuts / acronyms like `E2EE`, `URL`, `ID`, `2FA`, `TOTP`).
- Do not change `paradox-ui`'s existing `server_url` default or functional behavior verified by existing Rust unit tests.

## Review Focus

1. **Mid-flight interruption & reversal**: Clicking a modal close button or dragging a sheet and immediately re-opening/reversing mid-animation must start from the live presentation value and preserve velocity without snapping or jumping.
2. **Reduced-motion / reduced-transparency / high-contrast users**: With `prefers-reduced-motion: reduce`, springs settle immediately to target (opacity cross-fade only, no vestibular slide/scale); with `prefers-reduced-transparency: reduce`, glass surfaces fall back to solid opaque fills with no blur.
3. **Drag-to-dismiss vs inner scrolling inside modals**: Grabbing a modal header drags the sheet 1:1 with pointer capture and rubber-bands upward; scrolling inside `.modal-body` must never accidentally drag or dismiss the modal.
4. **Rapid session-tab / theme switching & broken drag-and-drop**: Switching `General / Coding / College` rapidly must smoothly retarget the sliding pill without leaving orphaned DOM state; dropping a file onto `.main-pane` must trigger `handleFileUpload` (previously broken selector `.panel-right`); toggling compact density and collapsible sidebar sections must visibly animate and apply.
5. **High-DPI canvas & Rust Orb resize / headless self-test**: `coreCanvas` must render crisply on `devicePixelRatio >= 2` without blurring; `paradox-ui --self-test` and Rust unit tests for `SpringValue` (convergence, interruption velocity carryover, zero/tiny `dt` clamp) must pass headlessly with no display server.

---

### Task 1: Build Dependency-Free Apple Fluid Physics & Gesture Engine (`fluid.js`)

**Files:**
- Create: `paradox/server/static/fluid.js`
- Test: Inline/Node verification script (run via `node`)

**Interfaces:**
- Produces global `window.ParadoxFluid` (and CommonJS `module.exports` for Node unit testing):
  - `project(velocityPxPerSec: number, decelerationRate?: number = 0.998): number`
  - `rubberband(overshoot: number, dimension: number, constant?: number = 0.55): number`
  - `prefersReducedMotion(): boolean`
  - `class Spring1D({ value, target, velocity, damping = 1.0, response = 0.35 })`:
    - `setTarget(target: number, velocity?: number)` (preserves live position & blends/carries velocity when `velocity` omitted)
    - `snap(value: number)` (zeroes velocity)
    - `step(dtSec: number): number` (clamps `dt <= 0.05`, sub-steps if needed for stability, supports critical `damping = 1.0`, under-damped `< 1.0`, and over-damped `> 1.0`)
    - `isSettled(eps?: number): boolean`
  - `class VelocityTracker(windowMs?: number = 120)`:
    - `add(pos: number, timeMs: number)`
    - `velocity(): number` (px/s computed across recent history)
    - `reset()`
  - `animateSpring(targetObj, propMap, opts, onFrame, onDone)` returning cancel/retarget controller
  - `computeAnchoredOrigin(triggerEl, popoverEl): string` (returns CSS `transform-origin` pointing back to trigger center)
  - `attachSheetDrag(modalEl, handleEl, { onDismiss, getBackdropEl })` (Pointer Events + `setPointerCapture`, grab-offset tracking, 10px hysteresis, upward rubber-banding, momentum projection snap + velocity handoff)
  - `bindPressFeedback(rootEl)` (instant `data-pressed="true"` on `pointerdown`, cancel on drag-away/pointercancel/pointerup)

- [ ] **Step 1: Write `paradox/server/static/fluid.js`** implementing the exact WWDC 2018 exponential projection, rubber-banding, `damping`/`response` harmonic oscillator, `VelocityTracker`, anchored `transform-origin`, sheet drag-to-dismiss, and instant pointer-down press feedback.
- [ ] **Step 2: Run Node.js unit assertions** verifying:
  - `project(1000, 0.998)` equals `499` (`(1000/1000)*0.998/0.002`)
  - `rubberband(0, 400)` is `0`, strictly sublinear (`rubberband(200, 400) < 200`), monotonic, and sign-preserving for negative overshoot
  - `Spring1D` with `damping = 1.0, response = 0.35` converges within `0.002` with zero overshoot
  - `Spring1D` with `damping = 0.8, response = 0.35` overshoots slightly and settles
  - Re-targeting mid-flight preserves live `value` and current `velocity` (no jump / no hard cut)
  - `VelocityTracker` reports accurate px/s across timestamped samples and ignores stale points outside `windowMs`

---

### Task 2: Apple-Grade Materials, Optical Typography, Accessibility & Motion CSS

**Files:**
- Modify: `paradox/server/static/styles.css`
- Modify: `paradox/server/static/index.html`
- Modify: `paradox/server/static/aim_trainer.html`

**Interfaces:**
- Consumes: `data-pressed`, `data-open` / `.is-open` / `.is-closing` classes, `.tab-indicator` sliding pill, `.collapsible-body` animated grid rows, `.compact-chat` density class, `.hud-toast.is-leaving`.
- Produces: Translucent frosted chrome (`backdrop-filter: blur() saturate()`), specular top-edge hairlines, scroll-edge fade masks, tactile toggle switches, instant `:active`/`[data-pressed]` scale feedback, modal backdrop dimming & depth push-back (`body.modal-open .workspace`), optical type hierarchy, smooth theme color transitions, and full `@media` accessibility support (`prefers-reduced-motion`, `prefers-reduced-transparency`, `prefers-contrast`).

- [ ] **Step 1: Upgrade `styles.css`** preserving all theme variables (`dark`, `midnight`, `emerald`, `amber`, `crimson`, `slate`, `frost`) and adding translucent surface tokens (`--glass-surface`, `--glass-heavy`, `--glass-hairline`, `--scrim`), scroll-edge masks on `.chat-feed` and `.sidebar`, custom iOS-style switches for `.toggle-row input[type="checkbox"]`, sliding `.tab-indicator`, spring-ready transform/opacity states for `.dropdown`, `.modal-backdrop`, `.modal`, `.actions-drawer`, `.scroll-bottom-btn`, `.task-panel`, `.error-banner`, `.hud-toast`, `.collapsible-body.is-collapsed`, and `body.compact-chat .chat-feed .msg`.
- [ ] **Step 2: Update `index.html`** to load `/static/fluid.js?v=41`, bump `styles.css?v=41` and `app.js?v=41`, add the `.tab-indicator` element inside `#sessionTabs`, add chevron indicators inside collapsible sidebar headers, wrap collapsible bodies in `.collapsible-body` cleanly without breaking any IDs, and ensure zero banned AI-slop strings.
- [ ] **Step 3: Polish `aim_trainer.html`** with translucent header, optical typography, `:active` target/button response, spring-like hit pulse via CSS compositor transform, and `prefers-reduced-motion` / `prefers-reduced-transparency` media rules.

---

### Task 3: Wire Fluid Springs, Gestures, Anchored Popovers & Bug Fixes into `app.js`

**Files:**
- Modify: `paradox/server/static/app.js`

**Interfaces:**
- Consumes: `window.ParadoxFluid` from Task 1 and state classes from Task 2.
- Fixes 5 verified audit defects:
  1. `.panel-right` → `.main-pane` so drag-and-drop file upload actually works.
  2. `btnLaunchAgentRun` finally text `"Run 2-agent DAG"` → `"Run 3-agent DAG"`.
  3. `btnPomoStart` text `"START"` / `"PAUSE"` → sentence-case `"Start"` / `"Pause"`.
  4. `collapsible-head` toggles `.is-collapsed` on target (CSS grid transition + chevron rotation) with crisp spring settle.
  5. `btnDensity` toggles `document.body.classList.toggle("compact-chat")` which now matches CSS rule.

- [ ] **Step 1: Upgrade `renderCore` canvas** with `devicePixelRatio` crisp Retina scaling, smooth critically-damped radial response, reduced-motion static soft glow, and theme-aware translucent ring.
- [ ] **Step 2: Upgrade `openModal` / `closeModal`** to animate backdrop opacity + workspace depth scale-back + modal materialize scale/blur via `Spring1D` (interruptible mid-flight!), trap Escape to close topmost open modal, and attach `ParadoxFluid.attachSheetDrag` on every `.modal-head` for 1:1 drag-to-dismiss with momentum projection and upward rubber-banding.
- [ ] **Step 3: Upgrade dropdowns (`hubDropdown`, `chatMoreDropdown`)** to compute anchored `transform-origin` from the trigger button, open/close smoothly with critically-damped scale + opacity + blur, keep `aria-expanded` in sync, and close on Escape / outside pointerdown.
- [ ] **Step 4: Upgrade `sessionTabs`** with a live sliding `.tab-indicator` pill driven by interruptible `Spring1D` X and width springs, plus smooth cross-fade on tab content swap.
- [ ] **Step 5: Upgrade `actionsDrawer`, `btnScrollBottom`, `errorBanner`, `showToast`** (spring-animated toast entrance + exit slide + swipe-to-dismiss via pointer capture!), and call `ParadoxFluid.bindPressFeedback(document)` for instant pointer-down feedback across every button and chip.
- [ ] **Step 6: Verify XSS & syntax safety**: run `node --check` on both `fluid.js` and `app.js`, and verify zero unescaped `.innerHTML` regressions against `evals/metrics.py`.

---

### Task 4: Apple HIG Palette, Optical Hierarchy & Spring Animations in Rust `paradox-ui`

**Files:**
- Modify: `desktop-rust/crates/paradox-ui/src/theme.rs`
- Modify: `desktop-rust/crates/paradox-ui/src/app.rs`

**Interfaces:**
- Produces in `theme.rs`:
  - Refined Apple dark-mode graphite/system-blue palette (`BG_OBSIDIAN` `#0E1116`, `BG_SURFACE` `#161B23`, `BG_ELEVATED` `#1F2631`, subtle hairline `BORDER_SLATE`, calm `ACCENT_CYAN` mapped to Apple System Blue `#409CFF`, `ACCENT_EMERALD` `#32D74B`, `ACCENT_AMBER` `#FFD60A` / soft amber `#FF9F0A`, `ACCENT_RED` `#FF453A`) — keeping exact existing `pub const` names so zero call sites break!
  - `pub struct SpringValue` (critically-damped `damping = 1.0`, `response = 0.32` default; `set_target`, `step(dt) -> f32`, `is_settled(eps) -> bool`, `value() -> f32`) with unit tests.
  - Refined widget rounding (`8` buttons/inputs, `12` cards, `14` windows/modals), hover/active press tint, calm spacing (`10x8` item spacing, `14x7` button padding).
- Updates in `app.rs`:
  - Smooth `SpringValue` animations driving:
    - Sliding active indicator pill on `Deck / Devices / Security` nav rail
    - Smooth Orb ↔ Deck transition alpha & calm breathing voice indicator (replacing harsh red strobe)
    - Smooth approval modal backdrop dimming scrim + subtle entrance scale
  - Calm, direct Apple sentence-case copy (keeping all existing features, tooltips, and tests intact):
    - Login header: clean `"Paradox"` + `"End-to-end encrypted companion · pnp/1"` (refined hierarchy, quiet badges)
    - Top bar: clean `"Protected · pnp/1"` pill, tabular RTT & saved metrics, `"This PC"` target pill, `"Float bar"` and `"Stop"` (quiet danger tint with Esc×2 tooltip)
    - Control Deck: calm metric cards with large crisp values and subtle captions, cohesive toggle pills (`Cursor overlay`, `Auto-speak`, `Auto-mic`), clean composer card with refined `Mic` / `Send` button hierarchy, clean activity log (subtle pill tags instead of harsh `[INFO]`)
    - Orb floating bar: clean hairline border (`1px` subtle white/blue highlight instead of heavy `1.5px` neon cyan box), calm status dot with soft translucent halo, sentence-case `"Live"` / `"Paused"`, `"Cursor"`, `"Auto-mic"`, `"Expand"`, `"Send"`, `"Mic"`, `"Stop"`, and clean status caption.
  - Request repaint smoothly *only* while springs or voice recording are active (`ctx.request_repaint_after(16ms)`), keeping idle CPU at ~0%.

- [ ] **Step 1: Update `theme.rs`** with Apple HIG graphite palette, refined widget styling, and `SpringValue` + unit tests (`converges_without_overshoot`, `retarget_preserves_value_and_velocity`, `clamps_large_dt`).
- [ ] **Step 2: Update `app.rs`** to wire `SpringValue` states, dimmed approval scrim, sliding nav pill, calm Orb floating bar, and refined optical spacing/typography across Login, Control Deck, Devices, Security, Orb, and Approval Modal.
- [ ] **Step 3: Run `cargo test -p paradox-ui`** (and check Linux build cleanly with `cargo check -p paradox-ui`).

---

### Task 5: End-to-End Verification, Eval Gates & Diff Audit

**Files:**
- Read-only verification across all modified files and existing eval/test suites.

- [ ] **Step 1: Run `node` unit tests for `fluid.js` and syntax checks** for `fluid.js` and `app.js`.
- [ ] **Step 2: Run Python evals & targeted pytest** (`.venv/bin/python -m evals.run_evals` and `.venv/bin/pytest tests/test_v2_architecture.py tests/test_fast_pc_control_and_gateway.py -q`).
- [ ] **Step 3: Run Rust checks** (`cargo test -p paradox-ui --locked` and `cargo build -p paradox-ui --release` or `--locked` check, plus verify `--self-test`).
- [ ] **Step 4: Run CSS/HTML structural & secret audit** (`git diff --stat`, brace balance, ID integrity check, verify zero regressions to `evals/latest_report.json` or eval dirtying).
- [ ] **Step 5: Summarize changes concisely** with clickable links, verification results, and note if user wants to commit/push (and restart running server if needed to serve fresh UI).

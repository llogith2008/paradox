/* Paradox Fluid Engine — Apple WWDC-inspired springs, projection & gestures (zero deps). */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.ParadoxFluid = api;
  }
})(typeof window !== "undefined" ? window : globalThis, function () {
  "use strict";

  const hasWindow = typeof window !== "undefined";
  const hasRaf = hasWindow && typeof window.requestAnimationFrame === "function";

  function prefersReducedMotion() {
    if (!hasWindow || typeof window.matchMedia !== "function") return false;
    return window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  /**
   * Apple's exact exponential deceleration projection (WWDC 2018 Designing Fluid Interfaces).
   * Projects where a gesture will naturally come to rest given release velocity (px/s).
   */
  function project(velocityPxPerSec, decelerationRate = 0.998) {
    if (!Number.isFinite(velocityPxPerSec) || decelerationRate <= 0 || decelerationRate >= 1) {
      return 0;
    }
    return ((velocityPxPerSec / 1000) * decelerationRate) / (1 - decelerationRate);
  }

  /**
   * Soft boundary rubber-banding — progressive resistance past an edge.
   */
  function rubberband(overshoot, dimension, constant = 0.55) {
    if (!Number.isFinite(overshoot) || !Number.isFinite(dimension) || dimension <= 0) {
      return 0;
    }
    if (overshoot === 0) return 0;
    const mag = (Math.abs(overshoot) * dimension * constant) / (dimension + constant * Math.abs(overshoot));
    return overshoot < 0 ? -mag : mag;
  }

  /**
   * Velocity history tracker using recent pointer events (px/s).
   */
  class VelocityTracker {
    constructor(windowMs = 120) {
      this.windowMs = windowMs;
      this.samples = [];
    }

    add(pos, timeMs) {
      const now = Number.isFinite(timeMs) ? timeMs : performance.now();
      this.samples.push({ pos, time: now });
      this._prune(now);
    }

    _prune(now) {
      const cutoff = now - this.windowMs;
      while (this.samples.length > 2 && this.samples[0].time < cutoff) {
        this.samples.shift();
      }
      if (this.samples.length > 16) {
        this.samples.splice(0, this.samples.length - 16);
      }
    }

    velocity() {
      if (this.samples.length < 2) return 0;
      const latest = this.samples[this.samples.length - 1];
      this._prune(latest.time);
      if (this.samples.length < 2) return 0;
      const first = this.samples[0];
      const dtSec = (latest.time - first.time) / 1000;
      if (dtSec <= 0.001) return 0;
      return (latest.pos - first.pos) / dtSec;
    }

    reset() {
      this.samples.length = 0;
    }
  }

  /**
   * Interruptible 1D spring parameterized by Apple's (damping ratio, response seconds).
   * - damping = 1.0 => critically damped (no overshoot, default for UI)
   * - damping ~ 0.8 => under-damped (subtle bounce for momentum releases)
   * - response      => approximate time scale in seconds (lower = snappier)
   */
  class Spring1D {
    constructor({ value = 0, target = 0, velocity = 0, damping = 1.0, response = 0.35 } = {}) {
      this.value = value;
      this.target = target;
      this.velocity = velocity;
      this.damping = Math.max(0.1, damping);
      this.response = Math.max(0.05, response);
    }

    setTarget(nextTarget, nextVelocity) {
      this.target = nextTarget;
      if (Number.isFinite(nextVelocity)) {
        this.velocity = nextVelocity;
      }
    }

    snap(value) {
      this.value = value;
      this.target = value;
      this.velocity = 0;
    }

    step(dtSec) {
      const clampedDt = Math.min(Math.max(dtSec, 0), 0.05);
      if (clampedDt === 0) return this.value;
      if (prefersReducedMotion()) {
        this.value = this.target;
        this.velocity = 0;
        return this.value;
      }

      const omega = (2 * Math.PI) / this.response;
      const zeta = this.damping;
      const stiffness = omega * omega;
      const dampingCoeff = 2 * zeta * omega;

      // Sub-step with symplectic Euler for unconditional visual stability on 60-240Hz displays.
      const subSteps = 4;
      const h = clampedDt / subSteps;
      let x = this.value;
      let v = this.velocity;
      for (let i = 0; i < subSteps; i++) {
        const disp = x - this.target;
        const accel = -stiffness * disp - dampingCoeff * v;
        v += accel * h;
        x += v * h;
      }
      this.value = x;
      this.velocity = v;

      if (this.isSettled(0.0008, 0.004)) {
        this.value = this.target;
        this.velocity = 0;
      }
      return this.value;
    }

    isSettled(posEps = 0.001, velEps = 0.01) {
      return Math.abs(this.value - this.target) <= posEps && Math.abs(this.velocity) <= velEps;
    }
  }

  /**
   * Drive a named set of Spring1D properties on a shared rAF loop.
   * Re-targeting preserves live values and current velocities automatically.
   */
  class SpringGroup {
    constructor(initialMap, defaults = {}) {
      this.springs = {};
      this.defaults = { damping: defaults.damping ?? 1.0, response: defaults.response ?? 0.35 };
      this._rafId = 0;
      this._lastTime = 0;
      this._onFrame = null;
      this._onDone = null;

      Object.keys(initialMap).forEach((k) => {
        const v = initialMap[k];
        this.springs[k] = new Spring1D({
          value: v,
          target: v,
          damping: this.defaults.damping,
          response: this.defaults.response,
        });
      });
    }

    values() {
      const out = {};
      Object.keys(this.springs).forEach((k) => {
        out[k] = this.springs[k].value;
      });
      return out;
    }

    snap(map) {
      Object.keys(map).forEach((k) => {
        if (this.springs[k]) this.springs[k].snap(map[k]);
      });
      this.stop();
      if (this._onFrame) this._onFrame(this.values());
    }

    animateTo(targets, opts = {}, onFrame = null, onDone = null) {
      if (onFrame) this._onFrame = onFrame;
      this._onDone = onDone;

      Object.keys(targets).forEach((k) => {
        const spec = targets[k];
        if (!this.springs[k]) {
          this.springs[k] = new Spring1D({ value: 0, target: 0, ...this.defaults });
        }
        const sp = this.springs[k];
        if (opts.damping != null) sp.damping = Math.max(0.1, opts.damping);
        if (opts.response != null) sp.response = Math.max(0.05, opts.response);
        if (typeof spec === "object" && spec !== null) {
          if (spec.damping != null) sp.damping = Math.max(0.1, spec.damping);
          if (spec.response != null) sp.response = Math.max(0.05, spec.response);
          sp.setTarget(spec.to, spec.velocity);
        } else {
          sp.setTarget(spec, opts.velocity);
        }
      });

      if (prefersReducedMotion() || !hasRaf) {
        Object.keys(this.springs).forEach((k) => {
          this.springs[k].snap(this.springs[k].target);
        });
        if (this._onFrame) this._onFrame(this.values());
        const done = this._onDone;
        this._onDone = null;
        if (done) done();
        return;
      }

      if (!this._rafId) {
        this._lastTime = performance.now();
        this._rafId = window.requestAnimationFrame((t) => this._tick(t));
      }
    }

    _tick(now) {
      const dt = (now - this._lastTime) / 1000;
      this._lastTime = now;

      let allSettled = true;
      Object.keys(this.springs).forEach((k) => {
        const sp = this.springs[k];
        sp.step(dt);
        if (!sp.isSettled(0.001, 0.01)) {
          allSettled = false;
        }
      });

      if (this._onFrame) this._onFrame(this.values());

      if (allSettled) {
        this._rafId = 0;
        const done = this._onDone;
        this._onDone = null;
        if (done) done();
      } else {
        this._rafId = window.requestAnimationFrame((t) => this._tick(t));
      }
    }

    stop() {
      if (this._rafId && hasWindow && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(this._rafId);
      }
      this._rafId = 0;
    }
  }

  /**
   * Compute a CSS transform-origin anchored to the trigger button center.
   */
  function computeAnchoredOrigin(triggerEl, popoverEl) {
    if (!triggerEl || !popoverEl) return "top right";
    const tRect = triggerEl.getBoundingClientRect();
    const pRect = popoverEl.getBoundingClientRect();
    if (pRect.width <= 0 || pRect.height <= 0) return "top right";
    const cx = tRect.left + tRect.width / 2 - pRect.left;
    const cy = tRect.top + tRect.height / 2 - pRect.top;
    const clampedX = Math.max(0, Math.min(pRect.width, cx));
    const clampedY = Math.max(-16, Math.min(pRect.height + 16, cy));
    return `${Math.round(clampedX)}px ${Math.round(clampedY)}px`;
  }

  /**
   * Attach 1:1 Pointer-Events drag-to-dismiss to a modal sheet header.
   * Respects grab offset, applies 10px drag hysteresis, rubber-bands upward,
   * and uses momentum projection + velocity handoff on release.
   */
  function attachSheetDrag(modalEl, handleEl, opts = {}) {
    if (!modalEl || !handleEl || handleEl.dataset.fluidDragBound === "1") return null;
    handleEl.dataset.fluidDragBound = "1";

    const onDismiss = typeof opts.onDismiss === "function" ? opts.onDismiss : () => {};
    const getBackdropEl = typeof opts.getBackdropEl === "function" ? opts.getBackdropEl : () => null;
    const spring = new SpringGroup({ y: 0, opacity: 1 }, { damping: 1.0, response: 0.34 });
    const tracker = new VelocityTracker(120);

    let activePointerId = null;
    let startY = 0;
    let baseOffsetY = 0;
    let dragging = false;

    function apply(v) {
      const y = v.y;
      modalEl.style.transform = Math.abs(y) < 0.05 ? "" : `translate3d(0, ${y.toFixed(2)}px, 0)`;
      const backdrop = getBackdropEl();
      if (backdrop && dragging) {
        const h = Math.max(240, modalEl.getBoundingClientRect().height || 400);
        const fade = Math.max(0.25, 1 - Math.max(0, y) / (h * 1.1));
        backdrop.style.opacity = fade.toFixed(3);
      }
    }

    function resetDragVisuals() {
      modalEl.classList.remove("is-dragging");
      modalEl.style.transform = "";
      const backdrop = getBackdropEl();
      if (backdrop) backdrop.style.opacity = "";
    }

    handleEl.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      if (e.target && e.target.closest("button, a, input, select, textarea")) return;
      if (prefersReducedMotion()) return;
      activePointerId = e.pointerId;
      startY = e.clientY;
      baseOffsetY = spring.springs.y.value;
      dragging = false;
      tracker.reset();
      tracker.add(e.clientY, e.timeStamp);
      spring.stop();
      try {
        handleEl.setPointerCapture(e.pointerId);
      } catch (_) {}
    });

    handleEl.addEventListener("pointermove", (e) => {
      if (activePointerId !== e.pointerId) return;
      const deltaY = e.clientY - startY;
      tracker.add(e.clientY, e.timeStamp);
      if (!dragging) {
        if (Math.abs(deltaY) < 10) return;
        dragging = true;
        modalEl.classList.add("is-dragging");
      }
      const rawY = baseOffsetY + deltaY;
      const sheetH = Math.max(240, modalEl.getBoundingClientRect().height || 420);
      const y = rawY < 0 ? rubberband(rawY, sheetH * 0.45, 0.45) : rawY;
      spring.springs.y.snap(y);
      apply({ y });
    });

    function finishDrag(e, cancelled) {
      if (activePointerId !== e.pointerId) return;
      activePointerId = null;
      try {
        if (handleEl.hasPointerCapture(e.pointerId)) {
          handleEl.releasePointerCapture(e.pointerId);
        }
      } catch (_) {}

      if (!dragging) return;
      dragging = false;
      modalEl.classList.remove("is-dragging");

      const currentY = spring.springs.y.value;
      const vY = cancelled ? 0 : tracker.velocity();
      const sheetH = Math.max(240, modalEl.getBoundingClientRect().height || 420);
      const projected = currentY + project(vY, 0.99);
      const dismissThreshold = Math.min(180, sheetH * 0.28);

      if (!cancelled && (projected > dismissThreshold || currentY > sheetH * 0.42)) {
        const backdrop = getBackdropEl();
        if (backdrop) backdrop.style.opacity = "";
        spring.animateTo(
          { y: { to: Math.max(sheetH * 0.72, 260), velocity: Math.max(0, vY), damping: 1.0, response: 0.28 } },
          {},
          apply,
          () => {
            resetDragVisuals();
            spring.snap({ y: 0 });
            onDismiss(vY);
          }
        );
      } else {
        const backdrop = getBackdropEl();
        if (backdrop) backdrop.style.opacity = "";
        spring.animateTo(
          { y: { to: 0, velocity: vY, damping: Math.abs(vY) > 120 ? 0.8 : 1.0, response: 0.36 } },
          {},
          apply,
          resetDragVisuals
        );
      }
    }

    handleEl.addEventListener("pointerup", (e) => finishDrag(e, false));
    handleEl.addEventListener("pointercancel", (e) => finishDrag(e, true));

    return {
      reset() {
        spring.snap({ y: 0 });
        resetDragVisuals();
      },
    };
  }

  /**
   * Instant pointer-down press feedback with ~10px drag-out cancel tolerance.
   */
  function bindPressFeedback(rootEl) {
    if (!rootEl || rootEl.dataset?.fluidPressBound === "1") return;
    if (rootEl.dataset) rootEl.dataset.fluidPressBound = "1";

    const selector = "button, .chip, .drop-item, .cmd-item, .session-tab, .artifact-pill, .theme-swatch";
    let pressedEl = null;
    let pointerId = null;
    let startX = 0;
    let startY = 0;

    function release() {
      if (pressedEl) {
        pressedEl.removeAttribute("data-pressed");
        pressedEl = null;
      }
      pointerId = null;
    }

    rootEl.addEventListener("pointerdown", (e) => {
      if (e.button !== 0) return;
      const hit = e.target && e.target.closest ? e.target.closest(selector) : null;
      if (!hit || hit.disabled) return;
      release();
      pressedEl = hit;
      pointerId = e.pointerId;
      startX = e.clientX;
      startY = e.clientY;
      hit.setAttribute("data-pressed", "true");
    }, { passive: true });

    rootEl.addEventListener("pointermove", (e) => {
      if (!pressedEl || e.pointerId !== pointerId) return;
      const rect = pressedEl.getBoundingClientRect();
      const pad = 10;
      const inside =
        e.clientX >= rect.left - pad &&
        e.clientX <= rect.right + pad &&
        e.clientY >= rect.top - pad &&
        e.clientY <= rect.bottom + pad;
      if (!inside) {
        pressedEl.removeAttribute("data-pressed");
      } else if (Math.hypot(e.clientX - startX, e.clientY - startY) < 400) {
        pressedEl.setAttribute("data-pressed", "true");
      }
    }, { passive: true });

    rootEl.addEventListener("pointerup", release, { passive: true });
    rootEl.addEventListener("pointercancel", release, { passive: true });
    if (hasWindow) {
      window.addEventListener("blur", release, { passive: true });
    }
  }

  return {
    project,
    rubberband,
    prefersReducedMotion,
    VelocityTracker,
    Spring1D,
    SpringGroup,
    computeAnchoredOrigin,
    attachSheetDrag,
    bindPressFeedback,
  };
});

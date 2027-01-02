(() => {
  const workspace = document.getElementById("workspace");
  const deckShell = document.getElementById("deckShell");
  const orbShell = document.getElementById("orbShell");

  document.getElementById("btnToggleRail")?.addEventListener("click", () => {
    workspace.classList.toggle("rail-closed");
  });

  document.getElementById("btnOpenLogs")?.addEventListener("click", () => {
    switchTab("settings");
  });

  document.getElementById("btnEnterOrb")?.addEventListener("click", () => {
    document.body.dataset.mode = "orb";
    deckShell.classList.add("hidden");
    orbShell.classList.remove("hidden");
  });

  document.getElementById("btnBackDeck")?.addEventListener("click", () => {
    document.body.dataset.mode = "deck";
    orbShell.classList.add("hidden");
    deckShell.classList.remove("hidden");
  });

  document.querySelectorAll("#themeSwatches .swatch").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.body.dataset.theme = btn.dataset.theme;
      document.querySelectorAll("#themeSwatches .swatch").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
    });
  });

  function switchTab(id) {
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === id));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${id}`));
  }

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // Expose deterministic hook for Playwright audit script.
  window.__PARADOX_PREVIEW__ = {
    setTheme(t) { document.body.dataset.theme = t; },
    setMode(m) {
      document.body.dataset.mode = m;
      const isOrb = m === "orb";
      deckShell.classList.toggle("hidden", isOrb);
      orbShell.classList.toggle("hidden", !isOrb);
    },
    setTab: switchTab,
  };
})();

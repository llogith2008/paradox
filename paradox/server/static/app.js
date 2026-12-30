(() => {
  const state = {
    mode: "idle", // idle | listening | thinking | speaking
    micActive: false,
    continuous: true,
    wakeWordEnabled: false,
    wakeWord: "paradox",
    voiceReply: true,
    autoReturn: true,
    bargeInWhileSpeaking: false,
    sttLang: "en-IN",
    audioLevel: 0,
    settings: null,
  };

  function esc(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  // DOM references
  const body = document.body;
  const coreStateText = document.getElementById("coreStateText");
  const liveCaptionText = document.getElementById("liveCaptionText");
  const chatFeed = document.getElementById("chatFeed");
  const emptyChat = document.getElementById("emptyChat");
  const chatForm = document.getElementById("chatForm");
  const chatInput = document.getElementById("chatInput");
  const btnMic = document.getElementById("btnMic");
  const btnStopInline = document.getElementById("btnStopInline");
  const btnEmergencyStop = document.getElementById("btnEmergencyStop");
  const errorBanner = document.getElementById("errorBanner");
  const errorText = document.getElementById("errorText");
  const netPill = document.getElementById("netPill");
  const netText = document.getElementById("netText");

  const indListening = document.getElementById("indListening");
  const indThinking = document.getElementById("indThinking");
  const indSpeaking = document.getElementById("indSpeaking");

  const toggleContinuous = document.getElementById("toggleContinuous");
  const toggleWakeWord = document.getElementById("toggleWakeWord");
  const toggleVoiceReply = document.getElementById("toggleVoiceReply");
  const sttLangSelect = document.getElementById("sttLangSelect");

  // Separate WebAudio pipelines so mic audio NEVER routes to speakers
  let audioCtx = null;
  let ttsAnalyser = null;
  let micAnalyser = null;
  let ttsFreqData = null;
  let micFreqData = null;
  let currentAudio = null;
  let currentAudioSource = null;
  let currentAudioUrl = null;
  let speakSessionId = 0;
  let activeChatController = null;
  let activeTtsController = null;
  let lastSpokenClean = "";
  let echoSuppressUntil = 0;
  let pausedForSpeech = false;
  let wantsContinuousMic = false;
  let resumeMicTimer = null;
  let lastVoiceSent = { text: "", at: 0 };
  let micStream = null;
  let micSource = null;

  function ensureAudioCtx() {
    if (!audioCtx) {
      const Ctx = window.AudioContext || window.webkitAudioContext;
      audioCtx = new Ctx();
      ttsAnalyser = audioCtx.createAnalyser();
      ttsAnalyser.fftSize = 128;
      ttsFreqData = new Uint8Array(ttsAnalyser.frequencyBinCount);
      // Connect ONLY ttsAnalyser to speakers once; micAnalyser stays strictly isolated
      ttsAnalyser.connect(audioCtx.destination);

      micAnalyser = audioCtx.createAnalyser();
      micAnalyser.fftSize = 128;
      micFreqData = new Uint8Array(micAnalyser.frequencyBinCount);
    }
    if (audioCtx.state === "suspended") {
      audioCtx.resume().catch(() => {});
    }
  }

  function normalizeTextForEcho(str) {
    return (str || "")
      .toLowerCase()
      .replace(/```[\s\S]*?```/g, " ")
      .replace(/[`*_~#>.,!?;:'"()[\]{}]/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function isEchoOfReply(transcript) {
    const inWindow = state.mode === "speaking" || Date.now() < echoSuppressUntil;
    if (!inWindow || !lastSpokenClean) return false;
    const norm = normalizeTextForEcho(transcript);
    if (!norm) return true;
    if (lastSpokenClean.includes(norm)) return true;
    const words = norm.split(" ").filter((w) => w.length > 2);
    if (words.length >= 2) {
      const hits = words.filter((w) => lastSpokenClean.includes(w)).length;
      if (hits / words.length >= 0.55) return true;
    }
    return false;
  }

  function clearResumeMicTimer() {
    if (resumeMicTimer) {
      clearTimeout(resumeMicTimer);
      resumeMicTimer = null;
    }
  }

  function pauseRecognitionForSpeech() {
    clearResumeMicTimer();
    echoSuppressUntil = Math.max(echoSuppressUntil, Date.now() + 2500);
    if (state.bargeInWhileSpeaking) return;
    if (state.micActive || recognition) {
      pausedForSpeech = true;
    }
    recognitionGen += 1;
    state.micActive = false;
    if (recognition) {
      const old = recognition;
      recognition = null;
      try {
        // abort() discards buffered speaker audio instead of flushing a late final result
        old.abort();
      } catch (_e) {}
    }
    stopMicVisualizer();
    btnMic.classList.remove("listening");
  }

  function setMode(newMode) {
    state.mode = newMode;
    body.setAttribute("data-state", newMode);
    const labels = {
      idle: "Ready",
      listening: "Listening",
      thinking: "Thinking",
      speaking: "Speaking",
    };
    coreStateText.textContent = labels[newMode] || "Ready";
    indListening.classList.toggle("active", newMode === "listening");
    indThinking.classList.toggle("active", newMode === "thinking");
    indSpeaking.classList.toggle("active", newMode === "speaking");
    btnMic.classList.toggle("listening", state.micActive);
  }

  function showError(msg) {
    errorText.textContent = msg;
    errorBanner.classList.remove("hidden");
  }

  document.getElementById("btnDismissError").addEventListener("click", () => {
    errorBanner.classList.add("hidden");
  });

  // --- CLOCK ---
  function updateClock() {
    const now = new Date();
    document.getElementById("clockReadout").textContent = now.toLocaleTimeString([], {
      hour12: false,
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  }
  setInterval(updateClock, 1000);
  updateClock();

  // --- RETINA CRITICALLY-DAMPED SIGNAL RING ---
  const canvas = document.getElementById("coreCanvas");
  const ctx = canvas.getContext("2d");
  const Fluid = window.ParadoxFluid || null;
  let pulsePhase = 0;
  let lastRenderMs = 0;
  let coreDpr = 1;
  const ringSpring = Fluid
    ? new Fluid.Spring1D({ value: 0, target: 0, damping: 1.0, response: 0.28 })
    : null;

  function sizeCoreCanvas() {
    if (!canvas) return;
    const dpr = Math.min(window.devicePixelRatio || 1, 3);
    const cssSize = 42;
    if (coreDpr !== dpr || canvas.width !== Math.round(cssSize * dpr)) {
      coreDpr = dpr;
      canvas.width = Math.round(cssSize * dpr);
      canvas.height = Math.round(cssSize * dpr);
    }
  }
  sizeCoreCanvas();
  window.addEventListener("resize", sizeCoreCanvas, { passive: true });

  function renderCore(now = 0) {
    if (document.hidden) {
      setTimeout(() => requestAnimationFrame(renderCore), 350);
      return;
    }
    const reduced = Fluid ? Fluid.prefersReducedMotion() : false;
    const targetFps = reduced ? 8 : (state.mode === "idle" ? 12 : 60);
    if (lastRenderMs && now - lastRenderMs < 1000 / targetFps) {
      requestAnimationFrame(renderCore);
      return;
    }
    const dtSec = lastRenderMs ? Math.min((now - lastRenderMs) / 1000, 0.05) : 0.016;
    lastRenderMs = now || performance.now();

    const w = canvas.width;
    const h = canvas.height;
    const s = w / 96;
    const cx = w / 2;
    const cy = h / 2;
    ctx.clearRect(0, 0, w, h);

    let level = 0;
    const activeAnalyser = state.mode === "speaking" ? ttsAnalyser : state.mode === "listening" ? micAnalyser : null;
    const activeFreq = state.mode === "speaking" ? ttsFreqData : state.mode === "listening" ? micFreqData : null;
    if (activeAnalyser && activeFreq) {
      activeAnalyser.getByteFrequencyData(activeFreq);
      let sum = 0;
      for (let i = 0; i < activeFreq.length; i++) sum += activeFreq[i];
      level = sum / (activeFreq.length * 255);
    } else if (state.mode === "thinking") {
      level = reduced ? 0.35 : (0.28 + 0.14 * Math.sin(pulsePhase * 2.2));
    }

    if (ringSpring) {
      ringSpring.setTarget(level);
      state.audioLevel = ringSpring.step(dtSec);
    } else {
      state.audioLevel += (level - state.audioLevel) * 0.28;
    }
    if (!reduced) pulsePhase += dtSec * 3.4;

    const accent = getComputedStyle(document.body).getPropertyValue("--accent").trim() || "#3b82f6";
    const baseR = (26 + state.audioLevel * 10) * s;

    ctx.strokeStyle = "rgba(147,160,178,0.18)";
    ctx.lineWidth = 2.2 * s;
    ctx.beginPath();
    ctx.arc(cx, cy, 35 * s, 0, Math.PI * 2);
    ctx.stroke();

    if (state.mode === "thinking") {
      ctx.strokeStyle = accent;
      ctx.lineWidth = 3.0 * s;
      ctx.lineCap = "round";
      ctx.beginPath();
      if (reduced) {
        ctx.arc(cx, cy, 35 * s, 0, Math.PI * 2);
      } else {
        ctx.arc(cx, cy, 35 * s, pulsePhase * 1.4, pulsePhase * 1.4 + Math.PI * 0.72);
      }
      ctx.stroke();
    } else if (state.mode === "listening" || state.mode === "speaking") {
      ctx.strokeStyle = accent;
      ctx.lineWidth = 3.0 * s;
      ctx.beginPath();
      ctx.arc(cx, cy, baseR, 0, Math.PI * 2);
      ctx.stroke();
    }

    ctx.fillStyle = state.mode === "idle" ? "rgba(147,160,178,0.55)" : accent;
    ctx.beginPath();
    ctx.arc(cx, cy, (8 + state.audioLevel * 6.5) * s, 0, Math.PI * 2);
    ctx.fill();

    requestAnimationFrame(renderCore);
  }
  requestAnimationFrame(renderCore);

  function renderDeltaStats(stats) {
    if (!stats) return;
    const fEl = document.getElementById("deltaFramesVal");
    const rEl = document.getElementById("deltaRoiVal");
    const sEl = document.getElementById("deltaSavedVal");
    const bEl = document.getElementById("deltaSkipBadge");
    const skipPct = Math.round((stats.skip_rate || 0) * 100);
    const savePct = Math.round((stats.byte_savings_rate || 0) * 100);
    if (fEl) fEl.textContent = String(stats.frames_seen || 0);
    if (rEl) rEl.textContent = String(stats.frames_roi || 0);
    if (sEl) sEl.textContent = `${savePct}%`;
    if (bEl) bEl.textContent = `${skipPct}% skipped`;
  }

  // --- TELEMETRY & WEBSOCKET ---
  function renderTelemetry(tel) {
    if (!tel) return;
    document.getElementById("hostLabel").textContent = `${tel.hostname} · ${tel.os}`;
    document.getElementById("valCpu").textContent = `${tel.cpu_percent}%`;
    document.getElementById("barCpu").style.width = `${Math.min(100, tel.cpu_percent)}%`;

    document.getElementById("valRam").textContent = `${tel.ram_used_gb} / ${tel.ram_total_gb} GB`;
    document.getElementById("barRam").style.width = `${Math.min(100, tel.ram_percent)}%`;

    document.getElementById("valDisk").textContent = `${tel.disk_free_gb} GB free`;
    document.getElementById("barDisk").style.width = `${Math.min(100, tel.disk_percent)}%`;

    const battMetric = document.getElementById("batteryMetric");
    if (tel.battery) {
      battMetric.classList.remove("hidden");
      const tag = tel.battery.plugged ? "AC" : "Battery";
      document.getElementById("valBatt").textContent = `${tel.battery.percent}% (${tag})`;
      document.getElementById("barBatt").style.width = `${Math.min(100, tel.battery.percent)}%`;
    } else {
      battMetric.classList.add("hidden");
    }

    netPill.classList.toggle("online", Boolean(tel.online));
    netPill.classList.toggle("offline", !tel.online);
    netText.textContent = tel.online ? "Online" : "Offline";
  }

  let ws = null;
  function connectWS() {
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.onmessage = (evt) => {
      const msg = JSON.parse(evt.data);
      if (msg.event === "telemetry") {
        renderTelemetry(msg.data);
      } else if (msg.event === "state" && state.mode !== "speaking") {
        setMode(msg.data.state === "idle" && state.micActive ? "listening" : msg.data.state);
      } else if (msg.event === "stop_all") {
        haltSpeakingAndListening(false);
      } else if (msg.event === "task_update") {
        renderTask(msg.data);
      } else if (msg.event === "screen_delta" && msg.data && msg.data.stream_stats) {
        renderDeltaStats(msg.data.stream_stats);
      } else if (msg.event === "orchestrator_event") {
        const ev = msg.data || {};
        const sumEl = document.getElementById("agentLiveSummary");
        if (sumEl && ev.type) {
          sumEl.textContent = `${ev.type.replace(/_/g, " ")} (${ev.run_id || ""})`;
        }
        const mAgents = document.getElementById("modalAgents");
        if (mAgents && !mAgents.classList.contains("hidden") && typeof loadAgentRuns === "function") {
          loadAgentRuns();
        }
      } else if (msg.event === "screen_indicator") {
        document.getElementById("indScreen").classList.toggle("active", Boolean(msg.data.active));
      } else if (msg.event === "camera_indicator") {
        document.getElementById("indCamera").classList.toggle("active", Boolean(msg.data.active));
      } else if (msg.event === "reminder_due") {
        const title = msg.data && msg.data.title ? msg.data.title : "Reminder due";
        liveCaptionText.textContent = `Reminder: ${title}`;
        if (state.voiceReply && !state.isSpeaking && !state.isThinking) {
          speakText(`Reminder: ${title}`, "english");
        }
      } else if (msg.event === "routine_alert") {
        const rt = msg.data || {};
        liveCaptionText.textContent = `Routine ${rt.name || ""}: ${rt.task_prompt || ""}`;
        if (state.voiceReply && rt.task_prompt && !state.isSpeaking && !state.isThinking) {
          speakText(`Scheduled routine ${rt.name || ""}: ${rt.task_prompt}`, "english");
        }
      } else if (msg.event === "system_alert") {
        const sa = msg.data || {};
        liveCaptionText.textContent = `${sa.title || "Alert"}: ${sa.message || ""}`;
        if (state.voiceReply && sa.message && !state.isSpeaking && !state.isThinking) {
          speakText(sa.message, "english");
        }
      } else if (msg.event === "hotkey_trigger") {
        btnMic.click();
      } else if (msg.event === "settings_updated") {
        loadSettings();
      } else if (msg.event === "history_cleared") {
        chatFeed.innerHTML = "";
        chatFeed.appendChild(emptyChat);
        emptyChat.classList.remove("hidden");
      }
    };
    ws.onclose = () => setTimeout(connectWS, 2500);
  }
  connectWS();

  // --- PHASE 2A TASK PROGRESS & CONFIRMATION ---
  const taskPanel = document.getElementById("taskPanel");
  const taskGoalText = document.getElementById("taskGoalText");
  const taskStatusBadge = document.getElementById("taskStatusBadge");
  const taskStepsList = document.getElementById("taskStepsList");
  const taskConfirmBox = document.getElementById("taskConfirmBox");
  const taskConfirmText = document.getElementById("taskConfirmText");

  function renderTask(task) {
    if (!task) {
      taskPanel.classList.add("hidden");
      return;
    }
    taskPanel.classList.remove("hidden");
    taskGoalText.textContent = (task.goal || "ACTIVE TASK").toUpperCase();
    taskStatusBadge.textContent = (task.status || "RUNNING").toUpperCase().replace(/_/g, " ");

    taskStepsList.innerHTML = "";
    (task.steps || []).forEach((s) => {
      const row = document.createElement("div");
      row.className = `task-step ${s.status}`;
      const label = document.createElement("span");
      label.textContent = `${s.index + 1}. ${s.tool}${s.reason ? " — " + s.reason : ""}`;
      const st = document.createElement("span");
      st.textContent = (s.status || "pending").toUpperCase().replace(/_/g, " ");
      row.appendChild(label);
      row.appendChild(st);
      taskStepsList.appendChild(row);
    });

    if (task.status === "awaiting_confirmation" && task.confirmation_prompt) {
      taskConfirmText.textContent = task.confirmation_prompt;
      taskConfirmBox.classList.remove("hidden");
    } else {
      taskConfirmBox.classList.add("hidden");
    }
  }

  async function resolvePendingConfirmation(approved) {
    setMode("thinking");
    try {
      const res = await fetch("/api/tasks/confirm", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ approved }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Confirmation failed");
      if (data.task) renderTask(data.task);
      if (data.assistant_message) {
        appendMessage(data.assistant_message);
        if (state.voiceReply) {
          await speakText(data.assistant_message.content, data.language || "english");
        } else {
          setMode(state.micActive ? "listening" : "idle");
        }
      }
    } catch (err) {
      showError(err.message);
      setMode(state.micActive ? "listening" : "idle");
    }
  }

  document.getElementById("btnTaskApprove").addEventListener("click", () => resolvePendingConfirmation(true));
  document.getElementById("btnTaskReject").addEventListener("click", () => resolvePendingConfirmation(false));

  async function loadToolsAndReminders() {
    const [toolsRes, remRes, winRes, macroRes, auditRes, rtRes, cliRes, readyRes, evalRes] = await Promise.all([
      fetch("/api/tools").then((r) => r.json()),
      fetch("/api/reminders").then((r) => r.json()),
      fetch("/api/apps/windows").then((r) => r.json()).catch(() => ({ windows: [], media_players: [] })),
      fetch("/api/macros").then((r) => r.json()).catch(() => ({ macros: [] })),
      fetch("/api/audit?limit=15").then((r) => r.json()).catch(() => ({ entries: [] })),
      fetch("/api/routines").then((r) => r.json()).catch(() => ({ routines: [] })),
      fetch("/api/cli-hub/status").then((r) => r.json()).catch(() => ({ hub_ready: false, installed: [] })),
      fetch("/api/system/readiness").then((r) => r.json()).catch(() => ({ items: [] })),
      fetch("/api/evals/latest").then((r) => r.json()).catch(() => ({ ok: false })),
    ]);

    const readyList = document.getElementById("readinessList");
    if (readyList) {
      readyList.innerHTML = "";
      (readyRes.items || []).forEach((item) => {
        const row = document.createElement("div");
        row.className = "memory-card";
        row.innerHTML = `<div><div class="model-title">${esc(item.label)} <span class="badge">${item.ready ? "Ready" : "Pending"}</span></div><div class="model-desc">${esc(item.detail)}</div></div>`;
        readyList.appendChild(row);
      });
    }
    const evalBox = document.getElementById("evalSummaryBox");
    if (evalBox && evalRes && evalRes.ok && evalRes.report) {
      const rp = evalRes.report;
      evalBox.classList.remove("hidden");
      evalBox.textContent = `Eval pass rate: ${Math.round((rp.overall_score || 0) * 100)}% (${rp.passed}/${rp.total}) · Frame-delta skip: ${Math.round(((rp.benchmarks || {}).frame_delta_skip_rate || 0) * 100)}% · Context compression: ${Math.round(((rp.benchmarks || {}).context_savings_rate || 0) * 100)}% · DAG speedup: ${((rp.benchmarks || {}).dag_parallel_speedup || 1).toFixed(2)}x`;
    }

    const wList = document.getElementById("liveWindowsList");
    if (wList) {
      wList.innerHTML = "";
      const wins = winRes.windows || [];
      const players = winRes.media_players || [];
      if (!wins.length && !players.length) {
        wList.innerHTML = '<p class="muted">No active desktop windows or media players detected.</p>';
      } else {
        players.forEach((p) => {
          const row = document.createElement("div");
          row.className = "memory-card";
          row.innerHTML = `
            <div>
              <div class="model-title">${esc(p.player)} <span class="badge">Media · ${esc(p.status || "")}</span></div>
              <div class="model-desc">${esc(p.title || "MPRIS2 media player")}</div>
            </div>
            <button class="hud-btn btn-media-toggle">Play/Pause</button>
          `;
          row.querySelector(".btn-media-toggle").addEventListener("click", async () => {
            await fetch("/api/media/control", {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ action: "toggle", player: p.player }),
            });
            loadToolsAndReminders();
          });
          wList.appendChild(row);
        });
        wins.slice(0, 8).forEach((w) => {
          const row = document.createElement("div");
          row.className = "memory-card";
          row.innerHTML = `
            <div>
              <div class="model-title">${esc(w.app || "App")} ${w.active ? '<span class="badge">Active</span>' : ""}</div>
              <div class="model-desc">${esc((w.title || "").slice(0, 75))}</div>
            </div>
            <button class="hud-btn btn-inspect-win">Inspect UI</button>
          `;
          row.querySelector(".btn-inspect-win").addEventListener("click", () => {
            closeModal("modalTools");
            sendMessage(`Inspect the UI elements inside ${w.app || w.title}`, "text");
          });
          wList.appendChild(row);
        });
      }
    }

    const mList = document.getElementById("macrosList");
    if (mList) {
      mList.innerHTML = "";
      const macros = macroRes.macros || [];
      if (!macros.length) {
        mList.innerHTML = '<p class="muted">No saved macros yet.</p>';
      } else {
        macros.forEach((m) => {
          const row = document.createElement("div");
          row.className = "memory-card";
          row.innerHTML = `
            <div>
              <div class="model-title">${esc(m.name)} <span class="badge">${(m.steps || []).length} steps</span></div>
              <div class="model-desc">${esc(m.description || "Saved workflow macro")}</div>
            </div>
            <div class="model-actions">
              <button class="hud-btn btn-run-macro">Run</button>
              <button class="hud-btn hud-btn-danger btn-del-macro">Delete</button>
            </div>
          `;
          row.querySelector(".btn-run-macro").addEventListener("click", async () => {
            await fetch(`/api/macros/${encodeURIComponent(m.name)}/run`, { method: "POST" });
            loadToolsAndReminders();
          });
          row.querySelector(".btn-del-macro").addEventListener("click", async () => {
            await fetch(`/api/macros/${encodeURIComponent(m.name)}`, { method: "DELETE" });
            loadToolsAndReminders();
          });
          mList.appendChild(row);
        });
      }
    }

    document.getElementById("toolsCountBadge").textContent = `${toolsRes.tools.length} tools`;
    const tList = document.getElementById("toolsCatalogList");
    tList.innerHTML = "";
    toolsRes.tools.forEach((t) => {
      const card = document.createElement("div");
      card.className = "model-card";
      card.innerHTML = `
        <div>
          <div class="model-title">${esc(t.name)} <span class="badge">${esc(t.category)}</span>${t.requires_confirmation ? ' <span class="badge">Confirm</span>' : ""}</div>
          <div class="model-desc">${esc(t.description)}</div>
        </div>
      `;
      tList.appendChild(card);
    });

    const rList = document.getElementById("remindersList");
    rList.innerHTML = "";
    if (!remRes.reminders.length) {
      rList.innerHTML = '<p class="muted">No reminders saved yet.</p>';
    } else {
      remRes.reminders.forEach((r) => {
        const row = document.createElement("div");
        row.className = "memory-card";
        row.innerHTML = `
          <div>
            <div class="model-title">${esc(r.title)} <span class="badge">${esc(r.status)}</span></div>
            <div class="model-desc">Due: ${esc(r.due_at)}</div>
          </div>
          <button class="hud-btn hud-btn-danger btn-del-rem">Delete</button>
        `;
        row.querySelector(".btn-del-rem").addEventListener("click", async () => {
          await fetch(`/api/reminders/${r.id}`, { method: "DELETE" });
          loadToolsAndReminders();
        });
        rList.appendChild(row);
      });
    }

    const aList = document.getElementById("auditLogList");
    if (aList) {
      aList.innerHTML = "";
      const entries = auditRes.entries || [];
      if (!entries.length) {
        aList.innerHTML = '<p class="muted">No executed tool events recorded yet.</p>';
      } else {
        entries.forEach((e) => {
          const row = document.createElement("div");
          row.className = "memory-card";
          row.innerHTML = `
            <div>
              <div class="model-title">${esc(e.tool_name)} <span class="badge">${e.ok ? "OK" : "Failed"}</span></div>
              <div class="model-desc">${esc((e.summary || "").slice(0, 120))}</div>
            </div>
          `;
          aList.appendChild(row);
        });
      }
    }

    const rtList = document.getElementById("routinesList");
    if (rtList) {
      rtList.innerHTML = "";
      const routines = rtRes.routines || [];
      if (!routines.length) {
        rtList.innerHTML = '<p class="muted">No scheduled routines yet.</p>';
      } else {
        routines.forEach((rt) => {
          const row = document.createElement("div");
          row.className = "memory-card";
          row.innerHTML = `
            <div>
              <div class="model-title">${esc(rt.name)} <span class="badge">${esc(rt.time_hhmm)} · ${esc(rt.days || "daily")}</span></div>
              <div class="model-desc">${esc(rt.task_prompt)}</div>
            </div>
            <button class="hud-btn hud-btn-danger btn-del-rt">Delete</button>
          `;
          row.querySelector(".btn-del-rt").addEventListener("click", async () => {
            await fetch(`/api/routines/${encodeURIComponent(rt.name)}`, { method: "DELETE" });
            loadToolsAndReminders();
          });
          rtList.appendChild(row);
        });
      }
    }

    const cliBadge = document.getElementById("cliHubBadge");
    const cliList = document.getElementById("cliHubList");
    if (cliBadge) {
      cliBadge.textContent = cliRes.hub_ready ? "Ready" : "Missing";
    }
    if (cliList) {
      cliList.innerHTML = "";
      const inst = cliRes.installed || [];
      if (!inst.length) {
        cliList.innerHTML = '<p class="muted">cli-hub ready. Ask Paradox to search or install wrappers.</p>';
      } else {
        inst.forEach((item) => {
          const row = document.createElement("div");
          row.className = "memory-card";
          row.innerHTML = `
            <div>
              <div class="model-title">${esc(item.entry_point)} <span class="badge">Installed</span></div>
              <div class="model-desc">${esc(item.path)}</div>
            </div>
          `;
          cliList.appendChild(row);
        });
      }
    }
  }

  const btnRefreshTools = document.getElementById("btnRefreshToolsModal");
  if (btnRefreshTools) {
    btnRefreshTools.addEventListener("click", () => loadToolsAndReminders());
  }

  // --- PHASE 2B SCREEN SHARE & INPUT AUTHORIZATION ---
  const btnScreenShare = document.getElementById("btnScreenShare");
  const indScreen = document.getElementById("indScreen");
  let screenStream = null;
  let screenVideo = null;
  let screenTimer = null;

  async function pushScreenFrame() {
    if (!screenVideo || screenVideo.readyState < 2) return;
    const w = screenVideo.videoWidth;
    const h = screenVideo.videoHeight;
    if (!w || !h) return;
    const off = document.createElement("canvas");
    off.width = w;
    off.height = h;
    off.getContext("2d").drawImage(screenVideo, 0, 0, w, h);
    const dataUrl = off.toDataURL("image/png");
    const resp = await fetch("/api/vision/frame-delta", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ image_base64: dataUrl }),
    }).then((r) => r.json()).catch(() => null);
    if (resp && resp.stream_stats) renderDeltaStats(resp.stream_stats);
  }

  async function startScreenShare() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
      showError("Screen sharing is unavailable in this browser.");
      return;
    }
    try {
      screenStream = await navigator.mediaDevices.getDisplayMedia({
        video: { frameRate: 2 },
        audio: false,
      });
      screenVideo = document.createElement("video");
      screenVideo.srcObject = screenStream;
      screenVideo.muted = true;
      await screenVideo.play();

      btnScreenShare.classList.add("active");
      btnScreenShare.textContent = "Screen on";
      indScreen.classList.add("active");

      await pushScreenFrame();
      screenTimer = setInterval(pushScreenFrame, 2000);
      screenStream.getVideoTracks()[0].onended = () => stopScreenShare();
    } catch (_err) {
      stopScreenShare();
    }
  }

  function stopScreenShare() {
    if (screenTimer) {
      clearInterval(screenTimer);
      screenTimer = null;
    }
    if (screenStream) {
      screenStream.getTracks().forEach((t) => t.stop());
      screenStream = null;
    }
    screenVideo = null;
    btnScreenShare.classList.remove("active");
    btnScreenShare.textContent = "Share screen";
    indScreen.classList.remove("active");
    fetch("/api/vision/screen-share/stop", { method: "POST" }).catch(() => {});
  }

  btnScreenShare.addEventListener("click", () => {
    if (screenStream) {
      stopScreenShare();
    } else {
      startScreenShare();
    }
  });

  document.getElementById("btnAuthorizeInput").addEventListener("click", async () => {
    const statusEl = document.getElementById("inputAuthStatus");
    statusEl.textContent = "Requesting Linux desktop input authorization...";
    try {
      const res = await fetch("/api/vision/authorize-input", { method: "POST" });
      const data = await res.json();
      statusEl.textContent = data.detail || (data.ok ? "Input authorized." : "Authorization failed.");
    } catch (err) {
      statusEl.textContent = err.message;
    }
  });

  document.getElementById("btnQuickScreenshot").addEventListener("click", () => {
    closeModal("modalTools");
    sendMessage("Take a screenshot and summarize what is on my screen.", "text");
  });

  async function openMiniDock(statusEl = null) {
    const res = await fetch("/api/dock/show", { method: "POST" }).then((r) => r.json());
    if (statusEl) {
      statusEl.textContent = res.ok ? "Opened PARADOX floating Mini-Dock." : (res.error || "Dock launch failed.");
    }
  }

  const btnLaunchDock = document.getElementById("btnLaunchDock");
  if (btnLaunchDock) {
    btnLaunchDock.addEventListener("click", () => openMiniDock(document.getElementById("inputAuthStatus")));
  }

  const btnHeaderMiniDock = document.getElementById("btnHeaderMiniDock");
  if (btnHeaderMiniDock) {
    btnHeaderMiniDock.addEventListener("click", () => openMiniDock());
  }

  document.getElementById("btnOpenTools").addEventListener("click", () => {
    openModal("modalTools");
    loadToolsAndReminders();
  });

  function showToast(msg) {
    const stack = document.getElementById("toastStack");
    if (!stack || !msg) return;
    const t = document.createElement("div");
    t.className = "hud-toast";
    t.textContent = msg;
    stack.appendChild(t);

    if (!Fluid) {
      setTimeout(() => t.remove(), 2400);
      return;
    }

    let dismissed = false;
    let timer = null;
    const sp = new Fluid.SpringGroup({ x: 0, y: 18, opacity: 0, scale: 0.94 }, { damping: 0.86, response: 0.34 });
    const apply = (v) => {
      t.style.opacity = Math.max(0, Math.min(1, v.opacity)).toFixed(3);
      t.style.transform = `translate3d(${v.x.toFixed(1)}px, ${v.y.toFixed(1)}px, 0) scale(${v.scale.toFixed(3)})`;
    };
    const dismiss = (vx = 0) => {
      if (dismissed) return;
      dismissed = true;
      if (timer) clearTimeout(timer);
      sp.animateTo(
        { x: { to: vx > 180 ? 180 : 0, velocity: vx }, y: 12, opacity: 0, scale: 0.95 },
        { damping: 1.0, response: 0.24 },
        apply,
        () => t.remove()
      );
    };
    apply(sp.values());
    sp.animateTo({ x: 0, y: 0, opacity: 1, scale: 1 }, {}, apply);
    timer = setTimeout(() => dismiss(0), 2600);

    // Swipe right to dismiss toast
    const vt = new Fluid.VelocityTracker(120);
    let pid = null;
    let sx = 0;
    t.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || dismissed) return;
      pid = e.pointerId;
      sx = e.clientX;
      vt.reset();
      vt.add(e.clientX, e.timeStamp);
      if (timer) clearTimeout(timer);
      sp.stop();
      try { t.setPointerCapture(pid); } catch (_) {}
    });
    t.addEventListener("pointermove", (e) => {
      if (pid !== e.pointerId) return;
      const dx = e.clientX - sx;
      vt.add(e.clientX, e.timeStamp);
      const x = dx < 0 ? Fluid.rubberband(dx, 140, 0.4) : dx;
      sp.springs.x.snap(x);
      sp.springs.opacity.snap(Math.max(0.25, 1 - Math.max(0, x) / 220));
      apply(sp.values());
    });
    const endSwipe = (e) => {
      if (pid !== e.pointerId) return;
      pid = null;
      const vx = vt.velocity();
      const projected = sp.springs.x.value + Fluid.project(vx, 0.99);
      if (projected > 72 || sp.springs.x.value > 90) {
        dismiss(Math.max(vx, 220));
      } else {
        sp.animateTo({ x: { to: 0, velocity: vx, damping: 0.85, response: 0.3 }, opacity: 1, scale: 1 }, {}, apply);
        timer = setTimeout(() => dismiss(0), 1800);
      }
    };
    t.addEventListener("pointerup", endSwipe);
    t.addEventListener("pointercancel", endSwipe);
  }

  async function copyWithFallback(str) {
    try {
      await navigator.clipboard.writeText(str);
      return true;
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = str;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (_) {}
      ta.remove();
      return ok;
    }
  }

  function renderRichText(container, rawText) {
    container.innerHTML = "";
    container.classList.add("msg-md");
    const text = String(rawText || "");
    const fenceRe = /```([a-zA-Z0-9_-]*)[ \t]*\r?\n([\s\S]*?)```/g;
    let lastIdx = 0;
    let match;

    const appendInline = (parent, line) => {
      const parts = line.split(/(`[^`]+`|\*\*[^*]+\*\*)/g);
      parts.forEach((part) => {
        if (!part) return;
        if (part.startsWith("`") && part.endsWith("`") && part.length >= 2) {
          const code = document.createElement("code");
          code.className = "inline-code";
          code.textContent = part.slice(1, -1);
          parent.appendChild(code);
        } else if (part.startsWith("**") && part.endsWith("**") && part.length >= 4) {
          const strong = document.createElement("strong");
          strong.textContent = part.slice(2, -2);
          parent.appendChild(strong);
        } else {
          parent.appendChild(document.createTextNode(part));
        }
      });
    };

    const appendProse = (prose) => {
      const lines = prose.split("\n");
      let listEl = null;
      let i = 0;
      while (i < lines.length) {
        const trimmed = lines[i].trim();
        if (!trimmed) {
          listEl = null;
          i++;
          continue;
        }
        if (trimmed.startsWith("|") && trimmed.endsWith("|") && i + 1 < lines.length && /^\|[\s:|-]+\|$/.test(lines[i + 1].trim())) {
          listEl = null;
          const tbl = document.createElement("table");
          tbl.className = "md-table";
          const thead = document.createElement("thead");
          const hr = document.createElement("tr");
          trimmed.slice(1, -1).split("|").forEach((c) => {
            const th = document.createElement("th");
            th.textContent = c.trim();
            hr.appendChild(th);
          });
          thead.appendChild(hr);
          tbl.appendChild(thead);
          const tbody = document.createElement("tbody");
          i += 2;
          while (i < lines.length && lines[i].trim().startsWith("|") && lines[i].trim().endsWith("|")) {
            const tr = document.createElement("tr");
            lines[i].trim().slice(1, -1).split("|").forEach((c) => {
              const td = document.createElement("td");
              td.textContent = c.trim();
              tr.appendChild(td);
            });
            tbody.appendChild(tr);
            i++;
          }
          tbl.appendChild(tbody);
          container.appendChild(tbl);
          continue;
        }
        if (/^[-*•]\s+/.test(trimmed)) {
          if (!listEl) {
            listEl = document.createElement("ul");
            container.appendChild(listEl);
          }
          const li = document.createElement("li");
          appendInline(li, trimmed.replace(/^[-*•]\s+/, ""));
          listEl.appendChild(li);
        } else {
          listEl = null;
          const p = document.createElement("p");
          appendInline(p, trimmed);
          container.appendChild(p);
        }
        i++;
      }
    };

    while ((match = fenceRe.exec(text)) !== null) {
      if (match.index > lastIdx) {
        appendProse(text.slice(lastIdx, match.index));
      }
      const lang = (match[1] || "code").toUpperCase();
      const codeStr = match[2].replace(/\n$/, "");
      const card = document.createElement("div");
      card.className = "code-card";
      const head = document.createElement("div");
      head.className = "code-head";
      const lbl = document.createElement("span");
      lbl.textContent = lang;
      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "msg-replay";
      copyBtn.textContent = "COPY CODE";
      copyBtn.addEventListener("click", async () => {
        if (await copyWithFallback(codeStr)) {
          copyBtn.textContent = "COPIED";
          showToast("Code copied to clipboard");
          setTimeout(() => { copyBtn.textContent = "COPY CODE"; }, 1400);
        }
      });
      head.appendChild(lbl);
      head.appendChild(copyBtn);
      const pre = document.createElement("pre");
      const codeEl = document.createElement("code");
      codeEl.textContent = codeStr;
      pre.appendChild(codeEl);
      card.appendChild(head);
      card.appendChild(pre);
      container.appendChild(card);
      lastIdx = fenceRe.lastIndex;
    }
    if (lastIdx < text.length) {
      appendProse(text.slice(lastIdx));
    }
  }

  // --- CHAT RENDERING ---
  function appendMessage(entry, task = null) {
    if (emptyChat) emptyChat.classList.add("hidden");
    const div = document.createElement("div");
    div.className = `msg ${entry.role === "user" ? "msg-user" : "msg-assistant"}`;

    const bodyText = document.createElement("div");
    if (entry.role === "assistant") {
      renderRichText(bodyText, entry.content);
    } else {
      const raw = String(entry.content || "");
      const imgMatches = [...raw.matchAll(/\[Attached image ([^\]]+?) at ([^\]]+?)\]/g)];
      const fileMatches = [...raw.matchAll(/\[Attached file ([^\]]+?) at ([^\]]+?)\]/g)];
      if (imgMatches.length || fileMatches.length) {
        const attWrap = document.createElement("div");
        attWrap.className = "msg-attachments";
        imgMatches.forEach((m) => {
          const img = document.createElement("img");
          img.src = `/api/docs/view?path=${encodeURIComponent(m[2])}`;
          img.alt = m[1];
          attWrap.appendChild(img);
        });
        fileMatches.forEach((m) => {
          const chip = document.createElement("span");
          chip.className = "attach-chip";
          chip.textContent = `📄 ${m[1]}`;
          attWrap.appendChild(chip);
        });
        div.appendChild(attWrap);
      }
      const cleanedUser = raw
        .replace(/\[Attached (?:image|file) [^\]]+? at [^\]]+?\]\n?/g, "")
        .replace(/^Analyze the attached file\(s\):\s*/i, "")
        .trim();
      bodyText.textContent = cleanedUser || (imgMatches.length ? "Sent image(s)" : "Sent file(s)");
    }
    div.appendChild(bodyText);

    if (entry.role === "assistant" && task && Array.isArray(task.steps)) {
      const withArt = [...task.steps].reverse().find((s) => s.data && s.data.artifact_url);
      if (withArt) {
        const wrap = document.createElement("div");
        wrap.className = "msg-artifact";
        const link = document.createElement("a");
        link.href = withArt.data.artifact_url;
        link.target = "_blank";
        const img = document.createElement("img");
        img.src = withArt.data.artifact_url;
        img.alt = "Captured artifact";
        link.appendChild(img);
        wrap.appendChild(link);
        div.appendChild(wrap);
      }

      const withCards = [...task.steps].reverse().find((s) => s.data && Array.isArray(s.data.cards) && s.data.cards.length);
      if (withCards) {
        const deck = document.createElement("div");
        deck.className = "flashcard-deck";
        withCards.data.cards.forEach((c) => {
          const fc = document.createElement("div");
          fc.className = "flashcard";
          fc.textContent = `Q: ${c.question} (tap to flip)`;
          let flipped = false;
          fc.addEventListener("click", () => {
            flipped = !flipped;
            fc.textContent = flipped ? `A: ${c.answer}` : `Q: ${c.question} (tap to flip)`;
          });
          deck.appendChild(fc);
        });
        div.appendChild(deck);
      }

      const withDoc = [...task.steps].reverse().find(
        (s) => s.data && s.data.path && (s.data.format === "pdf" || s.data.format === "docx" || s.data.format === "pptx" || s.data.format === "md")
      );
      if (withDoc) {
        const docBtn = document.createElement("a");
        docBtn.className = "hud-btn";
        docBtn.style.display = "inline-block";
        docBtn.style.marginTop = "8px";
        docBtn.style.textDecoration = "none";
        docBtn.href = `/api/docs/view?path=${encodeURIComponent(withDoc.data.path)}`;
        docBtn.target = "_blank";
        docBtn.textContent = `OPEN ${(withDoc.data.format || "DOC").toUpperCase()}: ${withDoc.data.filename || "Document"}`;
        div.appendChild(docBtn);
      }
    }

    const meta = document.createElement("div");
    meta.className = "msg-meta";
    const lang = (entry.language || "en").toUpperCase();
    const timeStr = entry.timestamp ? new Date(entry.timestamp).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
    const extra = entry.metadata && entry.metadata.latency_ms ? ` · ${entry.metadata.latency_ms}ms` : "";
    const left = document.createElement("span");
    left.textContent = `${lang} ${timeStr}${extra}`;
    meta.appendChild(left);

    if (entry.role === "assistant") {
      const replay = document.createElement("button");
      replay.className = "msg-replay";
      replay.textContent = "SPEAK";
      replay.addEventListener("click", () => speakText(entry.content, entry.language || "english"));
      meta.appendChild(replay);

      const copyBtn = document.createElement("button");
      copyBtn.className = "msg-replay";
      copyBtn.textContent = "COPY";
      copyBtn.addEventListener("click", async () => {
        try {
          await navigator.clipboard.writeText(entry.content || "");
          copyBtn.textContent = "COPIED";
          setTimeout(() => { copyBtn.textContent = "COPY"; }, 1400);
        } catch (_) {}
      });
      meta.appendChild(copyBtn);

      const urls = [...new Set((entry.content || "").match(/https?:\/\/[^\s)>"']+/g) || [])].slice(0, 2);
      urls.forEach((rawUrl) => {
        const cleanUrl = rawUrl.replace(/[.,;:!?]+$/, "");
        const openLink = document.createElement("a");
        openLink.className = "msg-replay";
        openLink.href = cleanUrl;
        openLink.target = "_blank";
        openLink.rel = "noopener noreferrer";
        openLink.style.textDecoration = "none";
        try {
          openLink.textContent = `OPEN ${new URL(cleanUrl).hostname.replace(/^www\./, "")}`;
        } catch (_) {
          openLink.textContent = "OPEN LINK";
        }
        meta.appendChild(openLink);
      });

      const moreBtn = document.createElement("button");
      moreBtn.className = "msg-replay";
      moreBtn.textContent = "EXPLAIN MORE";
      moreBtn.addEventListener("click", () => sendMessage("Explain that in more detail.", "text"));
      meta.appendChild(moreBtn);

      const retryBtn = document.createElement("button");
      retryBtn.className = "msg-replay";
      retryBtn.textContent = "↻ RETRY";
      retryBtn.addEventListener("click", () => {
        const users = [...chatFeed.querySelectorAll(".msg-user")];
        const prev = users.length ? users[users.length - 1].dataset.rawText : "";
        if (prev) sendMessage(prev, "text");
      });
      meta.appendChild(retryBtn);

      const starKey = (entry.content || "").slice(0, 80);
      const starBtn = document.createElement("button");
      starBtn.className = "msg-replay";
      const starredSet = JSON.parse(localStorage.getItem("paradox_starred") || "[]");
      if (starredSet.includes(starKey)) {
        div.classList.add("starred");
        starBtn.classList.add("starred-on");
      }
      starBtn.textContent = "★";
      starBtn.title = "Star / Pin message";
      starBtn.addEventListener("click", () => {
        const cur = new Set(JSON.parse(localStorage.getItem("paradox_starred") || "[]"));
        if (cur.has(starKey)) {
          cur.delete(starKey);
          div.classList.remove("starred");
          starBtn.classList.remove("starred-on");
        } else {
          cur.add(starKey);
          div.classList.add("starred");
          starBtn.classList.add("starred-on");
        }
        localStorage.setItem("paradox_starred", JSON.stringify([...cur]));
      });
      meta.appendChild(starBtn);
    } else {
      div.dataset.rawText = entry.content || "";
    }

    div.appendChild(meta);
    chatFeed.appendChild(div);
    chatFeed.scrollTop = chatFeed.scrollHeight;
  }

  async function loadHistory() {
    const res = await fetch("/api/history?limit=40");
    const data = await res.json();
    if (data.messages && data.messages.length > 0) {
      emptyChat.classList.add("hidden");
      data.messages.forEach(appendMessage);
    }
  }

  // --- TTS PLAYBACK + STREAMING AUDIO QUEUE + BARGE-IN STOP ---
  let audioQueue = [];
  let isPlayingQueue = false;
  let streamCompletedForSpeech = true;

  function stopAudioPlayback() {
    clearResumeMicTimer();
    speakSessionId += 1;
    audioQueue = [];
    isPlayingQueue = false;
    streamCompletedForSpeech = true;
    if (echoSuppressUntil > Date.now()) {
      echoSuppressUntil = Date.now() + 800;
    }
    if (activeTtsController) {
      activeTtsController.abort();
      activeTtsController = null;
    }
    if (currentAudioSource) {
      try {
        if (typeof currentAudioSource.stop === "function") currentAudioSource.stop();
        currentAudioSource.disconnect();
      } catch (_e) {}
      currentAudioSource = null;
    }
    if (currentAudio) {
      currentAudio.onended = null;
      currentAudio.onerror = null;
      currentAudio.pause();
      currentAudio.removeAttribute("src");
      currentAudio.load();
      currentAudio = null;
    }
    if (currentAudioUrl) {
      URL.revokeObjectURL(currentAudioUrl);
      currentAudioUrl = null;
    }
    if ("speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
  }

  function b64ToBlob(b64, mime = "audio/mpeg") {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new Blob([bytes], { type: mime });
  }

  function enqueueTtsChunk(chunk, sessionId) {
    if (sessionId !== speakSessionId) return;
    if (!state.voiceReply) return;
    pauseRecognitionForSpeech();
    audioQueue.push(chunk);
    if (!isPlayingQueue) {
      playNextQueuedChunk(sessionId);
    }
  }

  async function playNextQueuedChunk(sessionId) {
    if (sessionId !== speakSessionId) return;
    if (!audioQueue.length) {
      isPlayingQueue = false;
      if (streamCompletedForSpeech) {
        onSpeechDone();
      }
      return;
    }
    isPlayingQueue = true;
    pauseRecognitionForSpeech();
    const item = audioQueue.shift();
    setMode("speaking");
    liveCaptionText.textContent = (item.text || "").slice(0, 140);
    lastSpokenClean = normalizeTextForEcho((lastSpokenClean + " " + (item.text || "")).trim());
    echoSuppressUntil = Date.now() + Math.max(2500, (item.text || "").length * 90);

    if (item.audio_base64) {
      // Fast path: decode MP3 directly via WebAudio AudioBufferSourceNode
      try {
        ensureAudioCtx();
        if (audioCtx.state === "suspended") {
          await audioCtx.resume();
        }
        const bin = atob(item.audio_base64);
        const bytes = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
        const decoded = await audioCtx.decodeAudioData(bytes.buffer.slice(0));
        if (sessionId !== speakSessionId) return;
        const bufSrc = audioCtx.createBufferSource();
        bufSrc.buffer = decoded;
        bufSrc.connect(ttsAnalyser);
        currentAudioSource = bufSrc;
        bufSrc.onended = () => {
          if (currentAudioSource === bufSrc) {
            try { bufSrc.disconnect(); } catch (_e) {}
            currentAudioSource = null;
          }
          if (sessionId !== speakSessionId) return;
          playNextQueuedChunk(sessionId);
        };
        bufSrc.start(0);
        return;
      } catch (_decodeErr) {}

      try {
        const blob = b64ToBlob(item.audio_base64, "audio/mpeg");
        const objectUrl = URL.createObjectURL(blob);
        const audio = new Audio(objectUrl);
        currentAudioUrl = objectUrl;
        currentAudio = audio;

        ensureAudioCtx();
        const src = audioCtx.createMediaElementSource(audio);
        currentAudioSource = src;
        src.connect(ttsAnalyser);

        const cleanupAudio = () => {
          if (currentAudioSource) {
            try { currentAudioSource.disconnect(); } catch (_e) {}
            currentAudioSource = null;
          }
          if (currentAudioUrl) {
            URL.revokeObjectURL(currentAudioUrl);
            currentAudioUrl = null;
          }
          currentAudio = null;
        };

        audio.onended = () => {
          if (sessionId !== speakSessionId) return;
          cleanupAudio();
          playNextQueuedChunk(sessionId);
        };
        audio.onerror = () => {
          if (sessionId !== speakSessionId) return;
          cleanupAudio();
          playNextQueuedChunk(sessionId);
        };
        await audio.play();
        return;
      } catch (_e) {}
    }

    // Fallback when neural audio_base64 wasn't produced (offline)
    fallbackSpeak(item.text, item.language || "english", sessionId, () => {
      playNextQueuedChunk(sessionId);
    });
  }

  async function speakText(text, language = "english", options = {}) {
    stopAudioPlayback();
    const mySession = speakSessionId;
    const forcePreview = Boolean(options.forcePreview);
    if ((!state.voiceReply && !forcePreview) || !text) {
      setMode(state.micActive ? "listening" : "idle");
      return;
    }

    lastSpokenClean = normalizeTextForEcho(text);
    echoSuppressUntil = Date.now() + Math.max(3000, text.length * 90);
    setMode("speaking");
    liveCaptionText.textContent = text.slice(0, 140) + (text.length > 140 ? "..." : "");

    if (!forcePreview) {
      pauseRecognitionForSpeech();
      if (state.bargeInWhileSpeaking && state.continuous && state.autoReturn && !state.micActive) {
        startRecognition();
      }
    }

    const controller = new AbortController();
    activeTtsController = controller;

    try {
      const payload = { text, language };
      if (options.voiceOverride) payload.voice_override = options.voiceOverride;
      if (options.rateOverride !== undefined) payload.rate_override = options.rateOverride;

      const resp = await fetch("/api/voice/tts", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (mySession !== speakSessionId) return;
      if (!resp.ok) {
        throw new Error(`TTS HTTP ${resp.status}`);
      }

      const blob = await resp.blob();
      if (mySession !== speakSessionId) return;

      const objectUrl = URL.createObjectURL(blob);
      const audio = new Audio(objectUrl);
      currentAudioUrl = objectUrl;
      currentAudio = audio;

      ensureAudioCtx();
      const src = audioCtx.createMediaElementSource(audio);
      currentAudioSource = src;
      src.connect(ttsAnalyser);

      audio.onended = () => {
        if (mySession !== speakSessionId) return;
        stopAudioPlayback();
        onSpeechDone();
      };
      audio.onerror = () => {
        if (mySession !== speakSessionId) return;
        stopAudioPlayback();
        fallbackSpeak(text, language, mySession);
      };

      await audio.play();
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (mySession !== speakSessionId) return;
      fallbackSpeak(text, language, mySession);
    } finally {
      if (activeTtsController === controller) {
        activeTtsController = null;
      }
    }
  }

  function fallbackSpeak(text, language, sessionId, onFinished = null) {
    if (sessionId !== speakSessionId) return;
    const finishCb = onFinished || onSpeechDone;
    if ("speechSynthesis" in window) {
      const utter = new SpeechSynthesisUtterance(text);
      utter.lang = language === "tamil" ? "ta-IN" : "en-IN";
      utter.rate = state.settings?.voice?.speech_rate || 1.05;
      let finished = false;
      const done = () => {
        if (finished) return;
        finished = true;
        clearTimeout(guardTimer);
        if (sessionId === speakSessionId) finishCb();
      };
      // Safety guard in case Linux speechSynthesis fails to emit onend
      const guardTimer = setTimeout(done, Math.min(25000, Math.max(4000, text.length * 110)));
      utter.onend = done;
      utter.onerror = done;
      window.speechSynthesis.speak(utter);
    } else {
      fetch("/api/voice/tts/offline", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text, language }),
      }).finally(() => {
        if (sessionId === speakSessionId) finishCb();
      });
    }
  }

  function onSpeechDone() {
    clearResumeMicTimer();
    echoSuppressUntil = Date.now() + 550;
    const shouldResume =
      (wantsContinuousMic || pausedForSpeech) && state.continuous && state.autoReturn;

    if (shouldResume) {
      setMode("idle");
      liveCaptionText.textContent = "Resuming microphone...";
      const doneSession = speakSessionId;
      // Brief settle window before re-opening STT
      resumeMicTimer = setTimeout(() => {
        resumeMicTimer = null;
        if (doneSession !== speakSessionId) return;
        if (state.mode === "speaking" || state.mode === "thinking") return;
        pausedForSpeech = false;
        if (!state.micActive || !recognition) {
          startRecognition();
        } else {
          setMode("listening");
          liveCaptionText.textContent = state.wakeWordEnabled
            ? `Listening for "${state.wakeWord}"...`
            : "Listening... Speak naturally.";
        }
      }, 280);
    } else {
      pausedForSpeech = false;
      setMode(state.micActive ? "listening" : "idle");
    }
  }

  async function haltSpeakingAndListening(notifyServer = true) {
    wantsContinuousMic = false;
    pausedForSpeech = false;
    echoSuppressUntil = 0;
    clearResumeMicTimer();
    if (activeChatController) {
      activeChatController.abort();
      activeChatController = null;
    }
    stopAudioPlayback();
    if (notifyServer) {
      fetch("/api/voice/stop", { method: "POST" }).catch(() => {});
    }
    if (state.micActive) {
      stopRecognition();
    }
    setMode("idle");
    liveCaptionText.textContent = "Stopped. Standing by.";
  }

  btnStopInline.addEventListener("click", () => haltSpeakingAndListening(true));
  btnEmergencyStop.addEventListener("click", () => haltSpeakingAndListening(true));

  // --- SEND CHAT TURN (STREAMING + SENTENCE TTS) ---
  async function sendMessage(text, source = "text") {
    const trimmed = text.trim();
    if (!trimmed) return;

    if (source === "voice") {
      const now = Date.now();
      if (lastVoiceSent.text === trimmed.toLowerCase() && now - lastVoiceSent.at < 2000) {
        return;
      }
      lastVoiceSent = { text: trimmed.toLowerCase(), at: now };
    }

    // Interruption support: cancel any prior pending request & stop current TTS immediately
    if (activeChatController) {
      activeChatController.abort();
    }
    const controller = new AbortController();
    activeChatController = controller;

    stopAudioPlayback();
    const mySpeakSession = speakSessionId;
    streamCompletedForSpeech = false;
    lastSpokenClean = "";
    if (!state.bargeInWhileSpeaking && (source === "voice" || state.micActive)) {
      pauseRecognitionForSpeech();
    }
    setMode("thinking");
    liveCaptionText.textContent = `Processing: "${trimmed}"`;

    if (emptyChat) emptyChat.classList.add("hidden");
    let liveBubble = document.createElement("div");
    liveBubble.className = "msg msg-assistant";
    let liveBody = document.createElement("div");
    liveBody.className = "typing-dots";
    liveBody.innerHTML = "<span></span><span></span><span></span>";
    liveBubble.appendChild(liveBody);
    chatFeed.appendChild(liveBubble);
    chatFeed.scrollTop = chatFeed.scrollHeight;
    let streamedText = "";

    try {
      const resp = await fetch("/api/chat/stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: trimmed, source }),
        signal: controller.signal,
      });
      if (!resp.ok || !resp.body) {
        throw new Error(`Stream request failed (${resp.status})`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split("\n");
        buf = lines.pop() || "";

        for (const line of lines) {
          if (!line.trim()) continue;
          const pkt = JSON.parse(line);

          if (pkt.type === "stopped") {
            await haltSpeakingAndListening(false);
            return;
          }
          if (pkt.type === "error") {
            throw new Error(pkt.detail || "AI response failed");
          }
          if (pkt.type === "user_message") {
            appendMessage(pkt.user_message);
          } else if (pkt.type === "delta") {
            if (!liveBubble) {
              if (emptyChat) emptyChat.classList.add("hidden");
              liveBubble = document.createElement("div");
              liveBubble.className = "msg msg-assistant";
              liveBody = document.createElement("div");
              liveBubble.appendChild(liveBody);
              chatFeed.appendChild(liveBubble);
            }
            streamedText += pkt.delta;
            liveBody.className = "";
            liveBody.textContent = streamedText;
            chatFeed.scrollTop = chatFeed.scrollHeight;
          } else if (pkt.type === "tts_chunk") {
            if (state.voiceReply) {
              enqueueTtsChunk(pkt, mySpeakSession);
            }
          } else if (pkt.type === "done") {
            streamCompletedForSpeech = true;
            if (liveBubble) {
              liveBubble.remove();
              liveBubble = null;
            }
            appendMessage(pkt.assistant_message, pkt.task || null);
            playChime("done");
            if (pkt.task) {
              renderTask(pkt.task);
              recordTaskArtifacts(pkt.task);
            }
            if (pkt.assistant_message && pkt.assistant_message.content) {
              lastSpokenClean = normalizeTextForEcho(
                (lastSpokenClean + " " + pkt.assistant_message.content).trim()
              );
            }

            document.getElementById("activeModelLabel").textContent = pkt.model;
            document.getElementById("activeProviderLabel").textContent =
              pkt.provider.toUpperCase() + (pkt.used_fallback ? " (FALLBACK)" : "");
            document.getElementById("lastLatencyLabel").textContent = `${pkt.latency_ms} ms`;

            if (!state.voiceReply || (!isPlayingQueue && audioQueue.length === 0)) {
              onSpeechDone();
            }
          }
        }
      }
      streamCompletedForSpeech = true;
    } catch (err) {
      streamCompletedForSpeech = true;
      if (liveBubble) liveBubble.remove();
      if (err && err.name === "AbortError") return;
      showError(err.message);
      setMode(state.micActive ? "listening" : "idle");
    } finally {
      if (activeChatController === controller) {
        activeChatController = null;
      }
    }
  }

  chatForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const val = chatInput.value.trim();
    const files = pendingFiles.slice();
    if (!val && !files.length) return;
    chatInput.value = "";
    chatInput.style.height = "auto";
    pendingFiles = [];
    renderPendingAttachments();
    let fullPrompt = val;
    if (files.length) {
      const attachDesc = files.map((f) =>
        f.is_text
          ? `[Attached text file ${f.filename} (${f.path})]\n\`\`\`\n${f.preview}\n\`\`\``
          : `[Attached ${f.is_image ? "image" : "file"} ${f.filename} at ${f.path}]`
      ).join("\n");
      fullPrompt = val ? `${val}\n\n${attachDesc}` : `Analyze the attached file(s):\n${attachDesc}`;
    }
    sendMessage(fullPrompt, "text");
  });

  document.querySelectorAll(".chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      sendMessage(chip.dataset.prompt, "text");
    });
  });

  // --- VOICE RECOGNITION (CONTINUOUS + REAL-TIME INTERROGATION + OPTIONAL WAKE WORD) ---
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  let recognition = null;
  let recognitionGen = 0;

  const STOP_PHRASES = new Set([
    "stop", "stop speaking", "stop talking", "be quiet", "quiet", "silence",
    "shut up", "cancel", "halt", "pothum", "podhum", "niruthu",
    "stop paradox", "paradox stop",
  ]);

  function parseWakeClient(transcript) {
    const t = transcript.trim();
    if (!state.wakeWordEnabled) return { triggered: true, command: t };
    const ww = (state.wakeWord || "paradox").replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
    const re = new RegExp(`^(?:hey|hi|ok|okay|hello|yo)?\\s*(?:${ww}|paradox|ஜார்விஸ்)\\b[\\s,:-]*(.*)$`, "i");
    const m = t.match(re);
    if (m) return { triggered: true, command: m[1].trim() };
    const anywhere = t.match(new RegExp(`\\b(?:${ww}|paradox|ஜார்விஸ்)\\b[\\s,:-]*(.*)$`, "i"));
    if (anywhere) return { triggered: true, command: anywhere[1].trim() };
    return { triggered: false, command: "" };
  }

  async function startMicVisualizer() {
    try {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
      if (micStream && micStream.getTracks().some((t) => t.readyState === "live")) {
        return;
      }
      ensureAudioCtx();
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      micSource = audioCtx.createMediaStreamSource(micStream);
      // Strictly connect ONLY to micAnalyser (never to audioCtx.destination!)
      micSource.connect(micAnalyser);
    } catch (_e) {}
  }

  function stopMicVisualizer() {
    if (micSource) {
      try {
        micSource.disconnect();
      } catch (_e) {}
      micSource = null;
    }
    if (micStream) {
      micStream.getTracks().forEach((t) => t.stop());
      micStream = null;
    }
  }

  function startRecognition() {
    if (!SpeechRec) {
      showError("Web Speech recognition is unavailable in this browser. Please use Google Chrome or type commands.");
      return;
    }
    if (recognition) return;

    const myGen = ++recognitionGen;
    const rec = new SpeechRec();
    recognition = rec;
    rec.lang = state.sttLang;
    rec.continuous = true;
    rec.interimResults = true;

    rec.onstart = () => {
      if (myGen !== recognitionGen) return;
      state.micActive = true;
      if (state.mode !== "speaking" && state.mode !== "thinking") {
        setMode("listening");
      }
      liveCaptionText.textContent = state.wakeWordEnabled
        ? `Listening for "${state.wakeWord}"...`
        : "Listening... Speak naturally.";
    };

    rec.onresult = (event) => {
      if (myGen !== recognitionGen) return;
      if (!state.bargeInWhileSpeaking && (state.mode === "speaking" || pausedForSpeech || Date.now() < echoSuppressUntil)) {
        return;
      }
      let interim = "";
      let finalChunk = "";
      for (let i = event.resultIndex; i < event.results.length; i++) {
        const res = event.results[i];
        const transcript = res[0].transcript.trim();
        if (!res.isFinal) {
          interim += transcript + " ";
        } else if (transcript) {
          finalChunk += (finalChunk ? " " : "") + transcript;
        }
      }

      if (interim.trim()) {
        const interimNorm = interim.trim().toLowerCase().replace(/[^\w\s]/g, "").trim();
        // Only abort speech on explicit STOP phrase during interim (never random short echo syllables)
        if (state.mode === "speaking" && STOP_PHRASES.has(interimNorm)) {
          stopAudioPlayback();
          echoSuppressUntil = 0;
          pausedForSpeech = false;
          setMode("listening");
        }
        if (!isEchoOfReply(interim)) {
          liveCaptionText.textContent = interim.trim();
        }
      }

      if (finalChunk) {
        const normFinal = finalChunk.toLowerCase().replace(/[^\w\s]/g, "").trim();
        if (STOP_PHRASES.has(normFinal)) {
          stopAudioPlayback();
          echoSuppressUntil = 0;
          pausedForSpeech = false;
          if (activeChatController) {
            activeChatController.abort();
            activeChatController = null;
          }
          setMode("listening");
          liveCaptionText.textContent = "Speech interrupted. Listening...";
          return;
        }

        // Ignore PARADOX's own speaker echo during speaking and cooldown tail
        if (isEchoOfReply(finalChunk)) {
          return;
        }

        const parsed = parseWakeClient(finalChunk);
        if (parsed.triggered) {
          const cmd = parsed.command || "Hello Paradox";
          if (!state.continuous) {
            stopRecognition();
          }
          // Immediately stops speaking/replaying and answers the interrupting question
          sendMessage(cmd, "voice");
        } else {
          liveCaptionText.textContent = `Heard "${finalChunk}" (say "${state.wakeWord}" to activate)`;
        }
      }
    };

    rec.onerror = (ev) => {
      if (myGen !== recognitionGen) return;
      if (ev.error === "not-allowed" || ev.error === "service-not-allowed") {
        showError("Microphone access is blocked. Allow microphone permission in browser settings.");
        stopRecognition();
      } else if (ev.error === "audio-capture") {
        showError("No working microphone detected by the browser.");
        stopRecognition();
      } else if (ev.error === "network") {
        // Automatic fallback to local faster-whisper offline STT
        stopRecognition();
        startOfflineWhisperClip();
      }
    };

    rec.onend = () => {
      if (myGen !== recognitionGen) return;
      recognition = null;
      if (state.micActive && state.continuous) {
        // Always keep continuous listening alive (even during speaking/replaying for interruption)
        setTimeout(() => {
          if (myGen === recognitionGen && state.micActive && state.continuous) {
            startRecognition();
          }
        }, 200);
      } else if (!state.micActive && state.mode === "listening") {
        setMode("idle");
      }
    };

    startMicVisualizer();
    try {
      rec.start();
    } catch (_e) {}
  }

  function stopRecognition() {
    clearResumeMicTimer();
    recognitionGen += 1;
    state.micActive = false;
    if (recognition) {
      const old = recognition;
      recognition = null;
      try {
        old.abort();
      } catch (_e) {}
    }
    stopMicVisualizer();
    if (state.mode === "listening") setMode("idle");
  }

  let offlineRecorder = null;
  async function startOfflineWhisperClip() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia || offlineRecorder) {
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      const chunks = [];
      const rec = new MediaRecorder(stream);
      offlineRecorder = rec;
      state.micActive = true;
      setMode("listening");
      liveCaptionText.textContent = "VAD Listening (Whisper): Speak naturally — auto-sends on pause...";

      // Client-side WebAudio RMS VAD to stop ~650ms after end-of-speech instead of waiting 5s
      ensureAudioCtx();
      const vadSrc = audioCtx.createMediaStreamSource(stream);
      const vadAn = audioCtx.createAnalyser();
      vadAn.fftSize = 256;
      vadSrc.connect(vadAn);
      const vadBuf = new Uint8Array(vadAn.frequencyBinCount);
      let heardSpeech = false;
      let silenceSince = 0;
      const startedAt = performance.now();
      let vadTimer = null;

      rec.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) chunks.push(e.data);
      };
      rec.onstop = async () => {
        if (vadTimer) clearInterval(vadTimer);
        try { vadSrc.disconnect(); } catch (_e) {}
        stream.getTracks().forEach((t) => t.stop());
        offlineRecorder = null;
        state.micActive = false;
        setMode("thinking");
        liveCaptionText.textContent = "Transcribing locally with Whisper...";
        try {
          const blob = new Blob(chunks, { type: "audio/webm" });
          const fd = new FormData();
          fd.append("audio", blob, "clip.webm");
          const res = await fetch("/api/voice/stt", { method: "POST", body: fd });
          const data = await res.json();
          if (res.ok && data.text) {
            sendMessage(data.text, "voice");
          } else {
            showError(data.detail || "No speech detected in offline recording.");
            setMode("idle");
          }
        } catch (err) {
          showError(err.message);
          setMode("idle");
        }
      };
      rec.start();
      vadTimer = setInterval(() => {
        if (!offlineRecorder || offlineRecorder.state !== "recording") {
          clearInterval(vadTimer);
          return;
        }
        vadAn.getByteTimeDomainData(vadBuf);
        let sumSq = 0;
        for (let i = 0; i < vadBuf.length; i++) {
          const d = (vadBuf[i] - 128) / 128;
          sumSq += d * d;
        }
        const rms = Math.sqrt(sumSq / vadBuf.length);
        const now = performance.now();
        if (rms > 0.025) {
          heardSpeech = true;
          silenceSince = 0;
        } else if (heardSpeech) {
          if (!silenceSince) silenceSince = now;
          if (now - silenceSince >= 380) {
            offlineRecorder.stop();
          }
        }
        if (now - startedAt >= 8000) {
          offlineRecorder.stop();
        }
      }, 30);
    } catch (err) {
      offlineRecorder = null;
      showError("Offline microphone capture failed: " + err.message);
    }
  }

  btnMic.addEventListener("click", () => {
    if (offlineRecorder && offlineRecorder.state === "recording") {
      offlineRecorder.stop();
      return;
    }
    if (state.mode === "speaking") {
      stopAudioPlayback();
      echoSuppressUntil = 0;
      pausedForSpeech = false;
      wantsContinuousMic = true;
      if (!navigator.onLine || !SpeechRec) {
        startOfflineWhisperClip();
      } else {
        startRecognition();
      }
      return;
    }
    if (!navigator.onLine || !SpeechRec) {
      startOfflineWhisperClip();
      return;
    }
    if (state.micActive) {
      wantsContinuousMic = false;
      pausedForSpeech = false;
      stopRecognition();
      liveCaptionText.textContent = "Microphone muted.";
    } else {
      wantsContinuousMic = true;
      pausedForSpeech = false;
      echoSuppressUntil = 0;
      startRecognition();
    }
  });

  // --- SETTINGS & FLUID SPRING MODALS ---
  const modalControllers = new Map();
  const openModalStack = [];

  function syncBodyModalState() {
    document.body.classList.toggle("modal-open", openModalStack.length > 0);
  }

  function getModalController(id) {
    if (modalControllers.has(id)) return modalControllers.get(id);
    const backdrop = document.getElementById(id);
    if (!backdrop) return null;
    const sheet = backdrop.querySelector(".modal");
    const head = sheet ? sheet.querySelector(".modal-head") : null;
    const sp = Fluid
      ? new Fluid.SpringGroup({ opacity: 0, scale: 0.955, y: 18 }, { damping: 1.0, response: 0.34 })
      : null;

    let isOpen = false;
    let finishClose = null;
    let closeGuardTimer = null;
    const clearCloseGuard = () => {
      if (closeGuardTimer) {
        clearTimeout(closeGuardTimer);
        closeGuardTimer = null;
      }
    };
    const apply = (v) => {
      backdrop.style.opacity = Math.max(0, Math.min(1, v.opacity)).toFixed(3);
      if (sheet) {
        sheet.style.opacity = Math.max(0, Math.min(1, v.opacity)).toFixed(3);
        sheet.style.transform = `translate3d(0, ${v.y.toFixed(2)}px, 0) scale(${v.scale.toFixed(4)})`;
      }
      if (!isOpen && finishClose && v.opacity <= 0.025) {
        const done = finishClose;
        finishClose = null;
        clearCloseGuard();
        if (sp) sp.snap({ opacity: 0, scale: 0.965, y: 14 });
        done();
      }
    };

    const ctrl = {
      id,
      backdrop,
      sheet,
      open() {
        isOpen = true;
        finishClose = null;
        clearCloseGuard();
        if (!openModalStack.includes(id)) openModalStack.push(id);
        syncBodyModalState();
        backdrop.classList.remove("hidden");
        if (!sp) return;
        // Start from live presentation value if interrupted mid-close!
        if (sp.springs.opacity.value <= 0.01) {
          sp.snap({ opacity: 0, scale: 0.955, y: 18 });
        }
        apply(sp.values());
        sp.animateTo({ opacity: 1, scale: 1, y: 0 }, { damping: 1.0, response: 0.30 }, apply, () => {
          if (isOpen && sheet) {
            sheet.style.transform = "";
            sheet.style.opacity = "";
            backdrop.style.opacity = "";
          }
        });
      },
      close() {
        if (!isOpen && backdrop.classList.contains("hidden")) return;
        isOpen = false;
        clearCloseGuard();
        const idx = openModalStack.indexOf(id);
        if (idx >= 0) openModalStack.splice(idx, 1);
        syncBodyModalState();
        if (!sp) {
          backdrop.classList.add("hidden");
          return;
        }
        const finalize = () => {
          clearCloseGuard();
          if (!isOpen) {
            backdrop.classList.add("hidden");
            backdrop.style.opacity = "";
            if (sheet) {
              sheet.style.transform = "";
              sheet.style.opacity = "";
            }
          }
        };
        finishClose = finalize;
        // Safety fallback for throttled/software-rendered tabs so Escape never leaves a stuck scrim.
        closeGuardTimer = setTimeout(() => {
          if (!isOpen && finishClose) {
            const done = finishClose;
            finishClose = null;
            sp.snap({ opacity: 0, scale: 0.965, y: 14 });
            done();
          }
        }, 360);
        sp.animateTo({ opacity: 0, scale: 0.965, y: 14 }, { damping: 1.0, response: 0.20 }, apply, () => {
          finishClose = null;
          finalize();
        });
      },
    };

    backdrop.addEventListener("pointerdown", (e) => {
      if (e.target === backdrop) ctrl.close();
    });
    if (Fluid && sheet && head) {
      Fluid.attachSheetDrag(sheet, head, {
        getBackdropEl: () => backdrop,
        onDismiss: () => {
          isOpen = false;
          const idx = openModalStack.indexOf(id);
          if (idx >= 0) openModalStack.splice(idx, 1);
          syncBodyModalState();
          backdrop.classList.add("hidden");
          if (sp) sp.snap({ opacity: 0, scale: 0.955, y: 18 });
        },
      });
    }

    modalControllers.set(id, ctrl);
    return ctrl;
  }

  function openModal(id) {
    const ctrl = getModalController(id);
    if (ctrl) ctrl.open();
  }
  function closeModal(id) {
    const ctrl = getModalController(id);
    if (ctrl) ctrl.close();
  }
  document.querySelectorAll("[data-close]").forEach((btn) => {
    btn.addEventListener("click", () => closeModal(btn.dataset.close));
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && openModalStack.length > 0) {
      closeModal(openModalStack[openModalStack.length - 1]);
    }
  });

  async function loadSettings() {
    const res = await fetch("/api/settings");
    const s = await res.json();
    state.settings = s;
    state.continuous = s.voice.continuous_listening;
    state.wakeWordEnabled = s.voice.wake_word_enabled;
    state.wakeWord = s.voice.wake_word;
    state.voiceReply = s.voice.enabled;
    state.autoReturn = s.voice.auto_listen_after_speak;
    state.bargeInWhileSpeaking = Boolean(s.voice.barge_in_while_speaking);
    state.sttLang = s.voice.stt_lang || "en-IN";

    toggleContinuous.checked = state.continuous;
    toggleWakeWord.checked = state.wakeWordEnabled;
    toggleVoiceReply.checked = state.voiceReply;
    const toggleChimesEl = document.getElementById("toggleChimes");
    state.chimesEnabled = s.voice.chimes_enabled !== false;
    if (toggleChimesEl) toggleChimesEl.checked = state.chimesEnabled;
    sttLangSelect.value = state.sttLang;
    document.getElementById("toggleAutoReturn").checked = state.autoReturn;
    document.getElementById("toggleBargeIn").checked = state.bargeInWhileSpeaking;
    document.getElementById("inputWakeWord").value = state.wakeWord;
    document.getElementById("rangeSpeechRate").value = s.voice.speech_rate;
    document.getElementById("rateVal").textContent = `${s.voice.speech_rate.toFixed(2)}x`;
    document.getElementById("rangeTemperature").value = s.temperature;
    document.getElementById("tempVal").textContent = s.temperature.toFixed(2);
    document.getElementById("selectVerbosity").value = s.response_verbosity;
    const selPersona = document.getElementById("selectPersonality");
    if (selPersona) selPersona.value = s.personality || "friend";
    const theme = s.ui_theme || "dark";
    applyHudTheme(theme);

    document.getElementById("activeModelLabel").textContent = s.primary_model;
    document.getElementById("activeProviderLabel").textContent = s.primary_provider.toUpperCase();
  }

  async function savePartialSettings(patch) {
    const res = await fetch("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    state.settings = await res.json();
  }

  const promptHistory = [];
  let promptHistIdx = -1;

  function recordTaskArtifacts(task) {
    const strip = document.getElementById("artifactsStrip");
    if (!strip || !task || !Array.isArray(task.steps)) return;
    task.steps.forEach((s) => {
      const p = s && s.data && s.data.path;
      if (!p) return;
      if (strip.querySelector(`[data-path="${CSS.escape(p)}"]`)) return;
      strip.classList.remove("hidden");
      const a = document.createElement("a");
      a.className = "artifact-pill";
      a.dataset.path = p;
      a.href = `/api/docs/view?path=${encodeURIComponent(p)}`;
      a.target = "_blank";
      a.textContent = `↗ ${p.split("/").pop()}`;
      if (p.toLowerCase().endsWith(".html")) {
        a.addEventListener("click", (e) => {
          e.preventDefault();
          const pane = document.getElementById("livePreviewPane");
          const frame = document.getElementById("previewFrame");
          const titleEl = document.getElementById("previewTitle");
          if (pane && frame) {
            pane.classList.remove("hidden");
            frame.src = a.href;
            if (titleEl) titleEl.textContent = p.split("/").pop();
          }
        });
      }
      strip.appendChild(a);
    });
  }

  let pendingFiles = [];

  function renderPendingAttachments() {
    const box = document.getElementById("pendingAttachments");
    if (!box) return;
    box.innerHTML = "";
    box.classList.toggle("hidden", pendingFiles.length === 0);
    pendingFiles.forEach((f, idx) => {
      const chip = document.createElement("div");
      chip.className = "attach-chip";
      if (f.is_image && f.preview_url) {
        const img = document.createElement("img");
        img.className = "attach-thumb";
        img.src = f.preview_url;
        img.alt = f.filename;
        chip.appendChild(img);
      }
      const nameSpan = document.createElement("span");
      nameSpan.textContent = f.is_image ? `🖼 ${f.filename}` : `📄 ${f.filename}`;
      chip.appendChild(nameSpan);
      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "attach-remove";
      rm.textContent = "×";
      rm.addEventListener("click", () => {
        pendingFiles.splice(idx, 1);
        renderPendingAttachments();
      });
      chip.appendChild(rm);
      box.appendChild(chip);
    });
  }

  async function handleFileUpload(files) {
    const list = files instanceof FileList ? [...files] : (Array.isArray(files) ? files : [files]);
    for (const file of list) {
      if (!file) continue;
      const fd = new FormData();
      fd.append("file", file);
      showToast(`Uploading ${file.name}...`);
      try {
        const res = await fetch("/api/chat/upload", { method: "POST", body: fd }).then((r) => r.json());
        if (!res.ok) throw new Error(res.detail || "Upload failed");
        pendingFiles.push(res);
        renderPendingAttachments();
        showToast(`Attached ${res.filename}`);
      } catch (err) {
        showToast(err.message || "Upload failed");
      }
    }
    if (chatInput) chatInput.focus();
  }

  const chatFileInput = document.getElementById("chatFileInput");
  const btnAttachFile = document.getElementById("btnAttachFile");
  if (btnAttachFile && chatFileInput) {
    btnAttachFile.addEventListener("click", () => chatFileInput.click());
    chatFileInput.addEventListener("change", () => {
      if (chatFileInput.files && chatFileInput.files.length) {
        handleFileUpload(chatFileInput.files);
        chatFileInput.value = "";
      }
    });
  }

  const mainPane = document.querySelector(".main-pane");
  if (mainPane) {
    mainPane.addEventListener("dragover", (e) => { e.preventDefault(); mainPane.classList.add("drag-over"); });
    mainPane.addEventListener("dragleave", (e) => {
      if (e.target === mainPane) mainPane.classList.remove("drag-over");
    });
    mainPane.addEventListener("drop", (e) => {
      e.preventDefault();
      mainPane.classList.remove("drag-over");
      if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
        handleFileUpload(e.dataTransfer.files);
      }
    });
  }

  const btnExportChat = document.getElementById("btnExportChat");
  if (btnExportChat && chatFeed) {
    btnExportChat.addEventListener("click", () => {
      const lines = [];
      chatFeed.querySelectorAll(".msg").forEach((m) => {
        const who = m.classList.contains("msg-user") ? "User" : "PARADOX";
        const body = m.firstElementChild ? m.firstElementChild.textContent.trim() : m.textContent.trim();
        lines.push(`### ${who}\n\n${body}\n`);
      });
      if (!lines.length) return showToast("No messages to export.");
      const blob = new Blob([lines.join("\n---\n\n")], { type: "text/markdown" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `paradox-transcript-${new Date().toISOString().slice(0, 10)}.md`;
      a.click();
      URL.revokeObjectURL(url);
      showToast("Exported transcript (.md)");
    });
  }

  if (chatInput) {
    chatInput.addEventListener("input", () => {
      chatInput.style.height = "auto";
      chatInput.style.height = `${Math.min(120, chatInput.scrollHeight)}px`;
    });
    chatInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        const val = chatInput.value.trim();
        if (val) { promptHistory.unshift(val); promptHistIdx = -1; }
        chatForm.dispatchEvent(new Event("submit", { cancelable: true }));
      } else if (e.key === "ArrowUp" && !chatInput.value.trim() && promptHistory.length) {
        e.preventDefault();
        promptHistIdx = Math.min(promptHistory.length - 1, promptHistIdx + 1);
        chatInput.value = promptHistory[promptHistIdx];
        chatInput.dispatchEvent(new Event("input"));
      } else if (e.key === "ArrowDown" && promptHistIdx >= 0) {
        e.preventDefault();
        promptHistIdx -= 1;
        chatInput.value = promptHistIdx >= 0 ? promptHistory[promptHistIdx] : "";
        chatInput.dispatchEvent(new Event("input"));
      }
    });
  }

  const chatSearchInput = document.getElementById("chatSearchInput");
  if (chatSearchInput && chatFeed) {
    chatSearchInput.addEventListener("input", () => {
      const q = chatSearchInput.value.trim().toLowerCase();
      chatFeed.querySelectorAll(".msg").forEach((m) => {
        m.style.display = !q || m.textContent.toLowerCase().includes(q) ? "" : "none";
      });
    });
  }

  const btnZenMode = document.getElementById("btnZenMode");
  if (btnZenMode) {
    btnZenMode.addEventListener("click", () => {
      const on = document.body.classList.toggle("zen-chat");
      btnZenMode.textContent = on ? "FULL" : "ZEN";
      showToast(on ? "Zen Chat Mode ON" : "Standard HUD Restored");
    });
  }

  const btnScrollBottom = document.getElementById("btnScrollBottom");
  if (btnScrollBottom && chatFeed) {
    let scrollPillShown = false;
    const scrollPillSp = Fluid
      ? new Fluid.SpringGroup({ opacity: 0, y: 12, scale: 0.92 }, { damping: 1.0, response: 0.28 })
      : null;
    const applyScrollPill = (v) => {
      btnScrollBottom.style.opacity = Math.max(0, Math.min(1, v.opacity)).toFixed(3);
      btnScrollBottom.style.transform = `translate3d(0, ${v.y.toFixed(1)}px, 0) scale(${v.scale.toFixed(3)})`;
    };
    const setScrollPillVisible = (show) => {
      if (show === scrollPillShown) return;
      scrollPillShown = show;
      if (!scrollPillSp) {
        btnScrollBottom.classList.toggle("hidden", !show);
        return;
      }
      if (show) {
        btnScrollBottom.classList.remove("hidden");
        scrollPillSp.animateTo({ opacity: 1, y: 0, scale: 1 }, {}, applyScrollPill);
      } else {
        scrollPillSp.animateTo({ opacity: 0, y: 10, scale: 0.92 }, { response: 0.2 }, applyScrollPill, () => {
          if (!scrollPillShown) btnScrollBottom.classList.add("hidden");
        });
      }
    };
    chatFeed.addEventListener("scroll", () => {
      const dist = chatFeed.scrollHeight - chatFeed.scrollTop - chatFeed.clientHeight;
      setScrollPillVisible(dist >= 90);
    }, { passive: true });
    btnScrollBottom.addEventListener("click", () => {
      chatFeed.scrollTo({ top: chatFeed.scrollHeight, behavior: Fluid && Fluid.prefersReducedMotion() ? "auto" : "smooth" });
    });
  }

  // --- COMMAND PALETTE (Ctrl+K) ---
  const modalCmdPalette = document.getElementById("modalCmdPalette");
  const cmdPaletteInput = document.getElementById("cmdPaletteInput");
  const cmdPaletteList = document.getElementById("cmdPaletteList");
  const btnCmdPalette = document.getElementById("btnCmdPalette");
  const PALETTE_ITEMS = [
    { label: "Open Floating Mini-Dock", hint: "Ctrl+Y", run: () => openMiniDock() },
    { label: "Turn On Focus / Deep Work Mode", hint: "45 min", run: () => sendMessage("Turn on focus mode for 45 minutes", "text") },
    { label: "Turn Off Focus Mode", hint: "Restore", run: () => sendMessage("Turn off focus mode", "text") },
    { label: "Activate Coding Workspace", hint: "Profile", run: () => sendMessage("Activate coding workspace profile", "text") },
    { label: "Activate Study Workspace", hint: "Profile", run: () => sendMessage("Activate study workspace profile", "text") },
    { label: "Search Clipboard History", hint: "Tool", run: () => sendMessage("Show my recent clipboard history", "text") },
    { label: "Search Screen Recall Timeline", hint: "OCR", run: () => sendMessage("Search my screen recall history", "text") },
    { label: "Unread Email Digest", hint: "Inbox", run: () => sendMessage("Give me my unread email digest", "text") },
    { label: "Analyze Screen", hint: "Vision", run: () => sendMessage("What is currently visible on my screen?", "text") },
    { label: "Open Models & Providers", hint: "Modal", run: () => document.getElementById("btnOpenModels").click() },
    { label: "Open Voice Settings", hint: "Modal", run: () => document.getElementById("btnOpenVoice").click() },
    { label: "Open Tools & Macros", hint: "Modal", run: () => document.getElementById("btnOpenTools").click() },
  ];
  let paletteIdx = 0;

  function renderPalette(q = "") {
    if (!cmdPaletteList) return;
    const ql = q.trim().toLowerCase();
    const filtered = PALETTE_ITEMS.filter((it) => !ql || it.label.toLowerCase().includes(ql) || it.hint.toLowerCase().includes(ql));
    paletteIdx = Math.min(paletteIdx, Math.max(0, filtered.length - 1));
    cmdPaletteList.innerHTML = "";
    filtered.forEach((it, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `cmd-item${idx === paletteIdx ? " selected" : ""}`;
      const lbl = document.createElement("span");
      lbl.textContent = it.label;
      const hint = document.createElement("span");
      hint.className = "cmd-hint";
      hint.textContent = it.hint;
      btn.appendChild(lbl);
      btn.appendChild(hint);
      btn.addEventListener("click", () => {
        closeModal("modalCmdPalette");
        it.run();
      });
      cmdPaletteList.appendChild(btn);
    });
  }

  function openCmdPalette() {
    if (!modalCmdPalette) return;
    paletteIdx = 0;
    cmdPaletteInput.value = "";
    renderPalette("");
    openModal("modalCmdPalette");
    cmdPaletteInput.focus();
  }

  if (btnCmdPalette) btnCmdPalette.addEventListener("click", openCmdPalette);
  if (cmdPaletteInput) {
    cmdPaletteInput.addEventListener("input", () => { paletteIdx = 0; renderPalette(cmdPaletteInput.value); });
    cmdPaletteInput.addEventListener("keydown", (e) => {
      const items = cmdPaletteList.querySelectorAll(".cmd-item");
      if (e.key === "ArrowDown") { e.preventDefault(); paletteIdx = Math.min(items.length - 1, paletteIdx + 1); renderPalette(cmdPaletteInput.value); }
      else if (e.key === "ArrowUp") { e.preventDefault(); paletteIdx = Math.max(0, paletteIdx - 1); renderPalette(cmdPaletteInput.value); }
      else if (e.key === "Enter" && items[paletteIdx]) { e.preventDefault(); items[paletteIdx].click(); }
      else if (e.key === "Escape") { closeModal("modalCmdPalette"); }
    });
  }
  window.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (modalCmdPalette && modalCmdPalette.classList.contains("hidden")) openCmdPalette();
      else closeModal("modalCmdPalette");
    }
  });

  function playChime(kind = "done") {
    if (state.chimesEnabled === false) return;
    try {
      ensureAudioCtx();
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = "sine";
      osc.frequency.value = kind === "listen" ? 660 : (kind === "pomodoro" ? 880 : 520);
      gain.gain.setValueAtTime(0.05, audioCtx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, audioCtx.currentTime + 0.14);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start();
      osc.stop(audioCtx.currentTime + 0.14);
    } catch (_) {}
  }

  const toggleChimesEl = document.getElementById("toggleChimes");
  if (toggleChimesEl) {
    toggleChimesEl.addEventListener("change", () => {
      state.chimesEnabled = toggleChimesEl.checked;
      savePartialSettings({ voice: { chimes_enabled: state.chimesEnabled } });
      if (state.chimesEnabled) playChime("done");
      showToast(state.chimesEnabled ? "Sound Chimes ON" : "Sound Chimes OFF");
    });
  }

  document.querySelectorAll(".tile-btn[data-tile]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const r = await fetch("/api/window/tile", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ preset: btn.dataset.tile }),
      }).then((x) => x.json());
      showToast(r.summary || "Tiled");
    });
  });

  fetch("/api/weather").then((r) => r.json()).then((w) => {
    const el = document.getElementById("weatherBadge");
    if (el && w.ok && w.temp_c) el.textContent = `${w.temp_c}°C · ${w.desc}`;
  }).catch(() => {});

  fetch("/api/shortcuts").then((r) => r.json()).then((res) => {
    const bar = document.getElementById("shortcutsBar");
    if (!bar || !res.shortcuts) return;
    res.shortcuts.forEach((sc) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "chip";
      b.textContent = `↗ ${sc.name}`;
      b.addEventListener("click", () => {
        fetch("/api/shortcuts/open", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: sc.name }),
        });
      });
      bar.appendChild(b);
    });
  }).catch(() => {});

  fetch("/api/templates").then((r) => r.json()).then((res) => {
    const bar = document.getElementById("templatesBar");
    if (!bar || !res.templates) return;
    res.templates.forEach((tpl) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "chip";
      b.textContent = `✦ ${tpl.name}`;
      b.addEventListener("click", () => {
        if (chatInput) {
          chatInput.value = `${tpl.prompt} `;
          chatInput.dispatchEvent(new Event("input"));
          chatInput.focus();
        }
      });
      bar.appendChild(b);
    });
  }).catch(() => {});

  const sysVolSlider = document.getElementById("sysVolSlider");
  if (sysVolSlider) {
    sysVolSlider.addEventListener("change", async () => {
      const r = await fetch("/api/system/media", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "volume", value: Number(sysVolSlider.value) }),
      }).then((x) => x.json());
      showToast(r.summary || `Volume ${sysVolSlider.value}%`);
    });
  }

  const btnSysMute = document.getElementById("btnSysMute");
  if (btnSysMute) {
    btnSysMute.addEventListener("click", async () => {
      const r = await fetch("/api/system/media", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "toggle_mute" }),
      }).then((x) => x.json());
      showToast(r.summary || "Toggled mute");
    });
  }

  // --- ORIGIN-ANCHORED FLUID DROPDOWNS ---
  const btnHubMenu = document.getElementById("btnHubMenu");
  const hubDropdown = document.getElementById("hubDropdown");
  const btnChatMore = document.getElementById("btnChatMore");
  const chatMoreDropdown = document.getElementById("chatMoreDropdown");

  function createMenuController(trigger, menu) {
    if (!trigger || !menu) return null;
    let isOpen = false;
    let finishClose = null;
    let closeGuardTimer = null;
    const clearCloseGuard = () => {
      if (closeGuardTimer) {
        clearTimeout(closeGuardTimer);
        closeGuardTimer = null;
      }
    };
    const sp = Fluid
      ? new Fluid.SpringGroup({ opacity: 0, scale: 0.92, y: -6 }, { damping: 1.0, response: 0.24 })
      : null;
    const apply = (v) => {
      menu.style.opacity = Math.max(0, Math.min(1, v.opacity)).toFixed(3);
      menu.style.transform = `translate3d(0, ${v.y.toFixed(1)}px, 0) scale(${v.scale.toFixed(4)})`;
      if (!isOpen && finishClose && v.opacity <= 0.03) {
        const done = finishClose;
        finishClose = null;
        clearCloseGuard();
        if (sp) sp.snap({ opacity: 0, scale: 0.92, y: -6 });
        done();
      }
    };
    return {
      isOpen: () => isOpen,
      open() {
        isOpen = true;
        finishClose = null;
        clearCloseGuard();
        trigger.setAttribute("aria-expanded", "true");
        menu.classList.remove("hidden");
        if (Fluid) {
          menu.style.transformOrigin = Fluid.computeAnchoredOrigin(trigger, menu);
        }
        if (!sp) return;
        apply(sp.values());
        sp.animateTo({ opacity: 1, scale: 1, y: 0 }, { damping: 1.0, response: 0.24 }, apply);
      },
      close() {
        if (!isOpen && menu.classList.contains("hidden")) return;
        isOpen = false;
        clearCloseGuard();
        trigger.setAttribute("aria-expanded", "false");
        if (!sp) {
          menu.classList.add("hidden");
          return;
        }
        const finalize = () => {
          clearCloseGuard();
          if (!isOpen) menu.classList.add("hidden");
        };
        finishClose = finalize;
        closeGuardTimer = setTimeout(() => {
          if (!isOpen && finishClose) {
            const done = finishClose;
            finishClose = null;
            sp.snap({ opacity: 0, scale: 0.92, y: -6 });
            done();
          }
        }, 320);
        sp.animateTo({ opacity: 0, scale: 0.94, y: -5 }, { damping: 1.0, response: 0.16 }, apply, () => {
          finishClose = null;
          finalize();
        });
      },
      toggle() {
        if (isOpen) this.close();
        else this.open();
      },
    };
  }

  const hubMenuCtrl = createMenuController(btnHubMenu, hubDropdown);
  const chatMenuCtrl = createMenuController(btnChatMore, chatMoreDropdown);

  if (btnHubMenu && hubMenuCtrl) {
    btnHubMenu.addEventListener("click", (e) => {
      e.stopPropagation();
      if (chatMenuCtrl) chatMenuCtrl.close();
      hubMenuCtrl.toggle();
    });
    hubDropdown.addEventListener("click", () => hubMenuCtrl.close());
  }
  if (btnChatMore && chatMenuCtrl) {
    btnChatMore.addEventListener("click", (e) => {
      e.stopPropagation();
      if (hubMenuCtrl) hubMenuCtrl.close();
      chatMenuCtrl.toggle();
    });
    chatMoreDropdown.addEventListener("click", () => chatMenuCtrl.close());
  }
  document.addEventListener("pointerdown", (e) => {
    if (hubMenuCtrl && hubMenuCtrl.isOpen() && !hubDropdown.contains(e.target) && e.target !== btnHubMenu) {
      hubMenuCtrl.close();
    }
    if (chatMenuCtrl && chatMenuCtrl.isOpen() && !chatMoreDropdown.contains(e.target) && e.target !== btnChatMore) {
      chatMenuCtrl.close();
    }
  });
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (hubMenuCtrl) hubMenuCtrl.close();
      if (chatMenuCtrl) chatMenuCtrl.close();
    }
  });

  const btnToggleActions = document.getElementById("btnToggleActions");
  const actionsDrawer = document.getElementById("actionsDrawer");
  if (btnToggleActions && actionsDrawer) {
    let drawerOpen = false;
    const drawerSp = Fluid
      ? new Fluid.SpringGroup({ opacity: 0, y: 12 }, { damping: 1.0, response: 0.30 })
      : null;
    const applyDrawer = (v) => {
      actionsDrawer.style.opacity = Math.max(0, Math.min(1, v.opacity)).toFixed(3);
      actionsDrawer.style.transform = `translate3d(0, ${v.y.toFixed(1)}px, 0)`;
    };
    btnToggleActions.addEventListener("click", () => {
      drawerOpen = !drawerOpen;
      btnToggleActions.setAttribute("aria-expanded", String(drawerOpen));
      btnToggleActions.classList.toggle("active", drawerOpen);
      if (!drawerSp) {
        actionsDrawer.classList.toggle("hidden", !drawerOpen);
        return;
      }
      if (drawerOpen) {
        actionsDrawer.classList.remove("hidden");
        drawerSp.animateTo({ opacity: 1, y: 0 }, {}, applyDrawer);
      } else {
        drawerSp.animateTo({ opacity: 0, y: 10 }, { response: 0.2 }, applyDrawer, () => {
          if (!drawerOpen) actionsDrawer.classList.add("hidden");
        });
      }
    });
  }

  const btnPhonePair = document.getElementById("btnPhonePair");
  if (btnPhonePair) {
    btnPhonePair.addEventListener("click", async () => {
      openModal("modalPhonePair");
      const box = document.getElementById("phoneQrBox");
      const urlEl = document.getElementById("phonePairUrl");
      if (box) box.innerHTML = "Generating QR...";
      try {
        const res = await fetch("/api/lan-qr").then((r) => r.json());
        if (box) box.innerHTML = res.qr_svg || "";
        if (urlEl) urlEl.textContent = res.lan_url || "";
      } catch (_) {
        if (box) box.textContent = "Failed to generate QR.";
      }
    });
  }

  const btnClosePreview = document.getElementById("btnClosePreview");
  if (btnClosePreview) {
    btnClosePreview.addEventListener("click", () => {
      const pane = document.getElementById("livePreviewPane");
      if (pane) pane.classList.add("hidden");
    });
  }

  let fontIdx = 1;
  const fontClasses = ["font-sm", "", "font-lg"];
  const btnFontSize = document.getElementById("btnFontSize");
  if (btnFontSize) {
    btnFontSize.addEventListener("click", () => {
      document.body.classList.remove("font-sm", "font-lg");
      fontIdx = (fontIdx + 1) % fontClasses.length;
      if (fontClasses[fontIdx]) document.body.classList.add(fontClasses[fontIdx]);
      showToast(`Font: ${["Small", "Medium", "Large"][fontIdx]}`);
    });
  }

  const btnDensity = document.getElementById("btnDensity");
  if (btnDensity) {
    btnDensity.addEventListener("click", () => {
      const on = document.body.classList.toggle("compact-chat");
      showToast(on ? "Compact mode ON" : "Standard spacing");
    });
  }

  // --- SEGMENTED SESSION TABS WITH SLIDING SPRING PILL ---
  let currentSession = "general";
  const sessionTabsEl = document.getElementById("sessionTabs");
  const tabIndicator = document.getElementById("sessionTabIndicator");
  const tabSpring = Fluid
    ? new Fluid.SpringGroup({ x: 0, w: 72 }, { damping: 1.0, response: 0.30 })
    : null;

  function applyTabIndicator(v) {
    if (!tabIndicator) return;
    tabIndicator.style.width = `${Math.max(0, v.w).toFixed(1)}px`;
    tabIndicator.style.transform = `translate3d(${v.x.toFixed(1)}px, 0, 0)`;
  }

  function moveTabIndicator(tab, instant = false) {
    if (!tab || !tabIndicator || !sessionTabsEl) return;
    const x = tab.offsetLeft - 3;
    const w = tab.offsetWidth;
    if (!tabSpring || instant) {
      if (tabSpring) tabSpring.snap({ x, w });
      applyTabIndicator({ x, w });
    } else {
      tabSpring.animateTo({ x, w }, { damping: 1.0, response: 0.30 }, applyTabIndicator);
    }
  }

  document.querySelectorAll(".session-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      if (tab.dataset.session === currentSession) return;
      localStorage.setItem(`paradox_sess_${currentSession}`, chatFeed.innerHTML);
      document.querySelectorAll(".session-tab").forEach((t) => {
        t.classList.remove("active");
        t.setAttribute("aria-selected", "false");
      });
      tab.classList.add("active");
      tab.setAttribute("aria-selected", "true");
      moveTabIndicator(tab, false);
      currentSession = tab.dataset.session || "general";
      const saved = localStorage.getItem(`paradox_sess_${currentSession}`);
      if (saved !== null) chatFeed.innerHTML = saved;
      else chatFeed.innerHTML = "";
      showToast(`Session: ${tab.textContent}`);
    });
  });

  const initialTab = document.querySelector(".session-tab.active");
  if (initialTab) {
    requestAnimationFrame(() => moveTabIndicator(initialTab, true));
  }
  window.addEventListener("resize", () => {
    const active = document.querySelector(".session-tab.active");
    if (active) moveTabIndicator(active, true);
  }, { passive: true });

  let pomoSec = 25 * 60;
  let pomoTimer = null;
  const pomoReadout = document.getElementById("pomoReadout");
  const btnPomoStart = document.getElementById("btnPomoStart");
  const btnPomoReset = document.getElementById("btnPomoReset");
  function renderPomo() {
    if (!pomoReadout) return;
    const m = String(Math.floor(pomoSec / 60)).padStart(2, "0");
    const s = String(pomoSec % 60).padStart(2, "0");
    pomoReadout.textContent = `${m}:${s}`;
  }
  if (btnPomoStart) {
    btnPomoStart.addEventListener("click", () => {
      if (pomoTimer) {
        clearInterval(pomoTimer);
        pomoTimer = null;
        btnPomoStart.textContent = "Start";
      } else {
        btnPomoStart.textContent = "Pause";
        pomoTimer = setInterval(() => {
          pomoSec = Math.max(0, pomoSec - 1);
          renderPomo();
          if (pomoSec === 0) {
            clearInterval(pomoTimer);
            pomoTimer = null;
            btnPomoStart.textContent = "Start";
            showToast("Focus session complete. Take a 5-min break.");
            playChime("pomodoro");
          }
        }, 1000);
      }
    });
  }
  if (btnPomoReset) {
    btnPomoReset.addEventListener("click", () => {
      if (pomoTimer) { clearInterval(pomoTimer); pomoTimer = null; }
      if (btnPomoStart) btnPomoStart.textContent = "Start";
      pomoSec = 25 * 60;
      renderPomo();
    });
  }

  const btnShortcuts = document.getElementById("btnShortcuts");
  if (btnShortcuts) {
    btnShortcuts.addEventListener("click", () => openModal("modalShortcuts"));
  }

  document.querySelectorAll(".collapsible-head[data-collapse]").forEach((hdr) => {
    hdr.addEventListener("click", () => {
      const target = document.getElementById(hdr.dataset.collapse);
      if (target) {
        const collapsed = target.classList.toggle("is-collapsed");
        hdr.setAttribute("aria-expanded", String(!collapsed));
      }
    });
  });

  const btnStarFilter = document.getElementById("btnStarFilter");
  if (btnStarFilter && chatFeed) {
    btnStarFilter.addEventListener("click", () => {
      const on = btnStarFilter.classList.toggle("active-filter");
      chatFeed.querySelectorAll(".msg").forEach((m) => {
        m.style.display = !on || m.classList.contains("starred") ? "" : "none";
      });
      showToast(on ? "Showing starred messages" : "Showing all messages");
    });
  }

  const selPersona = document.getElementById("selectPersonality");
  if (selPersona) {
    selPersona.addEventListener("change", () => {
      savePartialSettings({ personality: selPersona.value });
      showToast(`Persona: ${selPersona.value}`);
    });
  }

  function applyHudTheme(theme) {
    document.body.setAttribute("data-theme", theme);
    document.querySelectorAll(".theme-swatch").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.theme === theme);
    });
  }

  document.querySelectorAll(".theme-swatch").forEach((btn) => {
    btn.addEventListener("click", () => {
      const th = btn.dataset.theme;
      applyHudTheme(th);
      savePartialSettings({ ui_theme: th });
      showToast(`Theme: ${btn.title || th}`);
    });
  });

  toggleContinuous.addEventListener("change", () => {
    state.continuous = toggleContinuous.checked;
    wantsContinuousMic = state.continuous && state.micActive;
    savePartialSettings({ voice: { continuous_listening: state.continuous } });
    if (state.continuous && !state.micActive && !pausedForSpeech && state.mode !== "speaking") {
      wantsContinuousMic = true;
      startRecognition();
    }
  });

  toggleWakeWord.addEventListener("change", () => {
    state.wakeWordEnabled = toggleWakeWord.checked;
    savePartialSettings({ voice: { wake_word_enabled: state.wakeWordEnabled } });
  });

  toggleVoiceReply.addEventListener("change", () => {
    state.voiceReply = toggleVoiceReply.checked;
    savePartialSettings({ voice: { enabled: state.voiceReply } });
  });

  sttLangSelect.addEventListener("change", () => {
    state.sttLang = sttLangSelect.value;
    savePartialSettings({ voice: { stt_lang: state.sttLang } });
    if (state.micActive) {
      stopRecognition();
      startRecognition();
    }
  });

  // Models modal
  async function loadModels(live = false) {
    const res = await fetch(`/api/models?live=${live}`);
    const data = await res.json();

    const healthParts = Object.entries(data.providers).map(([name, info]) => {
      const status = !info.configured ? "NOT CONFIGURED" : info.healthy === true ? "ONLINE" : info.healthy === false ? "UNREACHABLE" : "CONFIGURED";
      return `${name.toUpperCase()}: ${status}`;
    });
    document.getElementById("providerHealthRow").querySelector("span").textContent = healthParts.join("  |  ");

    const list = document.getElementById("modelList");
    list.innerHTML = "";
    data.models.forEach((m) => {
      const card = document.createElement("div");
      card.className = `model-card ${m.is_primary ? "active" : ""}`;
      card.innerHTML = `
        <div>
          <div class="model-title">${esc(m.label)} <span class="badge">${esc(m.provider)} · ${esc(m.role)}</span></div>
          <div class="model-desc">${esc(m.description)}</div>
        </div>
        <div class="model-actions">
          <button class="hud-btn btn-set-primary" ${!m.configured ? "disabled" : ""}>${m.is_primary ? "Active" : "Set primary"}</button>
          <button class="hud-btn btn-set-fallback" ${!m.configured ? "disabled" : ""}>${m.is_fallback ? "Fallback" : "Set fallback"}</button>
        </div>
      `;
      card.querySelector(".btn-set-primary").addEventListener("click", async () => {
        await fetch("/api/models/select", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ provider: m.provider, model: m.id, target: "primary" }),
        });
        await loadSettings();
        await loadModels(false);
      });
      card.querySelector(".btn-set-fallback").addEventListener("click", async () => {
        await fetch("/api/models/select", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ provider: m.provider, model: m.id, target: "fallback" }),
        });
        await loadModels(false);
      });
      list.appendChild(card);
    });
  }

  document.getElementById("btnOpenModels").addEventListener("click", () => {
    openModal("modalModels");
    loadModels(false);
  });
  document.getElementById("btnQuickSwitchModel").addEventListener("click", () => {
    openModal("modalModels");
    loadModels(false);
  });
  document.getElementById("btnProbeProviders").addEventListener("click", () => loadModels(true));
  document.getElementById("rangeTemperature").addEventListener("input", (e) => {
    document.getElementById("tempVal").textContent = parseFloat(e.target.value).toFixed(2);
  });
  document.getElementById("rangeTemperature").addEventListener("change", (e) => {
    savePartialSettings({ temperature: parseFloat(e.target.value) });
  });
  document.getElementById("selectVerbosity").addEventListener("change", (e) => {
    savePartialSettings({ response_verbosity: e.target.value });
  });

  // Voice modal
  async function loadVoices() {
    const res = await fetch("/api/voices");
    const data = await res.json();
    const fillSelect = (id, filterLang, selectedVal) => {
      const sel = document.getElementById(id);
      sel.innerHTML = "";
      data.voices
        .filter((v) => !filterLang || v.lang === filterLang || filterLang === "all")
        .forEach((v) => {
          const opt = document.createElement("option");
          opt.value = v.id;
          opt.textContent = v.label;
          if (v.id === selectedVal) opt.selected = true;
          sel.appendChild(opt);
        });
    };
    const vConf = state.settings?.voice || {};
    fillSelect("selectVoiceEn", "all", vConf.voice_en);
    fillSelect("selectVoiceTanglish", "all", vConf.voice_tanglish);
    fillSelect("selectVoiceTa", "tamil", vConf.voice_ta);
  }

  document.getElementById("btnOpenVoice").addEventListener("click", async () => {
    await loadVoices();
    openModal("modalVoice");
  });

  document.getElementById("rangeSpeechRate").addEventListener("input", (e) => {
    document.getElementById("rateVal").textContent = `${parseFloat(e.target.value).toFixed(2)}x`;
  });

  document.getElementById("btnSaveVoice").addEventListener("click", async () => {
    const rate = parseFloat(document.getElementById("rangeSpeechRate").value);
    const wake = document.getElementById("inputWakeWord").value.trim() || "paradox";
    const autoRet = document.getElementById("toggleAutoReturn").checked;
    const bargeIn = document.getElementById("toggleBargeIn").checked;
    state.wakeWord = wake;
    state.autoReturn = autoRet;
    state.bargeInWhileSpeaking = bargeIn;
    await savePartialSettings({
      voice: {
        voice_en: document.getElementById("selectVoiceEn").value,
        voice_tanglish: document.getElementById("selectVoiceTanglish").value,
        voice_ta: document.getElementById("selectVoiceTa").value,
        speech_rate: rate,
        wake_word: wake,
        auto_listen_after_speak: autoRet,
        barge_in_while_speaking: bargeIn,
      },
    });
    closeModal("modalVoice");
  });

  document.getElementById("btnTestVoice").addEventListener("click", () => {
    const selectedVoice = document.getElementById("selectVoiceEn").value;
    const selectedRate = parseFloat(document.getElementById("rangeSpeechRate").value) || 1.05;
    speakText("Online and ready. Voice systems are clear and listening.", "english", {
      forcePreview: true,
      voiceOverride: selectedVoice,
      rateOverride: selectedRate,
    });
  });

  // Memory modal
  async function loadMemories() {
    const res = await fetch("/api/memories");
    const data = await res.json();
    const list = document.getElementById("memoryList");
    list.innerHTML = "";
    if (!data.memories.length) {
      list.innerHTML = '<p class="muted">No long-term memories stored yet.</p>';
      return;
    }
    data.memories.forEach((m) => {
      const row = document.createElement("div");
      row.className = "memory-card";
      row.innerHTML = `
        <div>
          <div class="model-title">${esc(m.key)} <span class="badge">${esc(m.category)}</span></div>
          <div class="model-desc">${esc(m.value)}</div>
        </div>
        <div class="model-actions">
          <button class="hud-btn btn-edit-mem">Edit</button>
          <button class="hud-btn hud-btn-danger btn-del-mem">Delete</button>
        </div>
      `;
      row.querySelector(".btn-edit-mem").addEventListener("click", async () => {
        const next = prompt(`Update value for "${m.key}":`, m.value);
        if (next && next.trim()) {
          const r = await fetch(`/api/memories/${m.id}`, {
            method: "PUT",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ value: next.trim() }),
          });
          if (!r.ok) {
            const e = await r.json();
            showError(e.detail || "Failed to update memory");
          }
          loadMemories();
        }
      });
      row.querySelector(".btn-del-mem").addEventListener("click", async () => {
        await fetch(`/api/memories/${m.id}`, { method: "DELETE" });
        loadMemories();
      });
      list.appendChild(row);
    });
  }

  document.getElementById("btnOpenMemory").addEventListener("click", async () => {
    openModal("modalMemory");
    loadMemories();
    try {
      const lan = await fetch("/api/system/lan-info").then((r) => r.json());
      const lbl = document.getElementById("lanCompanionText");
      if (lbl && lan.lan_url) lbl.textContent = `Mobile LAN URL: ${lan.lan_url}`;
    } catch (_e) {}
  });

  document.getElementById("btnExportBackup").addEventListener("click", async () => {
    const data = await fetch("/api/backup/export").then((r) => r.json());
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `paradox-backup-${new Date().toISOString().slice(0, 10)}.json`;
    a.click();
    URL.revokeObjectURL(a.href);
  });

  document.getElementById("btnRestoreBackup").addEventListener("click", () => {
    document.getElementById("inputBackupFile").click();
  });

  document.getElementById("inputBackupFile").addEventListener("change", async (e) => {
    const file = e.target.files[0];
    if (!file) return;
    try {
      const payload = JSON.parse(await file.text());
      await fetch("/api/backup/restore", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      loadMemories();
    } catch (err) {
      showError("Backup import failed: " + err.message);
    }
    e.target.value = "";
  });

  document.getElementById("memoryAddForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    const category = document.getElementById("memCategory").value;
    const key = document.getElementById("memKey").value.trim();
    const value = document.getElementById("memValue").value.trim();
    const res = await fetch("/api/memories", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ category, key, value }),
    });
    if (!res.ok) {
      const err = await res.json();
      showError(err.detail || "Could not save memory");
      return;
    }
    document.getElementById("memKey").value = "";
    document.getElementById("memValue").value = "";
    loadMemories();
  });

  document.getElementById("btnClearHistory").addEventListener("click", async () => {
    if (confirm("Clear all conversation history?")) {
      await fetch("/api/history", { method: "DELETE" });
    }
  });

  // --- PHASE 3B WHATSAPP BRIDGE MODAL ---
  const modalWhatsApp = document.getElementById("modalWhatsApp");
  const waStatusText = document.getElementById("waStatusText");
  const waQrBox = document.getElementById("waQrBox");
  const waQrImg = document.getElementById("waQrImg");
  const waContactsList = document.getElementById("waContactsList");
  const btnOpenWhatsApp = document.getElementById("btnOpenWhatsApp");
  let waPollTimer = null;

  function renderWaState(st) {
    if (!st) return;
    const label = (st.state || "disconnected").toUpperCase().replace(/_/g, " ");
    waStatusText.textContent = `Status: ${label}${st.error ? " — " + st.error : ""}`;
    btnOpenWhatsApp.classList.toggle("active", Boolean(st.connected));
    if (st.qr_data_url) {
      waQrImg.src = st.qr_data_url;
      waQrBox.classList.remove("hidden");
    } else {
      waQrBox.classList.add("hidden");
    }
    if (st.connected && waPollTimer) {
      clearInterval(waPollTimer);
      waPollTimer = null;
      loadWaContacts("");
    }
  }

  async function refreshWaStatus(connect = false) {
    const res = await fetch(`/api/whatsapp/status?connect=${connect}`);
    const st = await res.json();
    renderWaState(st);
    return st;
  }

  async function loadWaContacts(q = "") {
    const res = await fetch(`/api/whatsapp/contacts?q=${encodeURIComponent(q)}`);
    const data = await res.json();
    waContactsList.innerHTML = "";
    const contacts = data.contacts || [];
    if (!contacts.length) {
      waContactsList.innerHTML = `<p class="muted">${esc(data.bridge_error || "No contacts found.")}</p>`;
      return;
    }
    contacts.forEach((c) => {
      const row = document.createElement("div");
      row.className = "memory-card";
      row.innerHTML = `
        <div>
          <div class="model-title">${esc(c.name)}</div>
          <div class="model-desc">${esc(c.preview || "WhatsApp chat")}</div>
        </div>
        <button class="hud-btn">Message</button>
      `;
      row.querySelector("button").addEventListener("click", () => {
        closeModal("modalWhatsApp");
        chatInput.value = `Send WhatsApp message to ${c.name}: `;
        chatInput.focus();
      });
      waContactsList.appendChild(row);
    });
  }

  btnOpenWhatsApp.addEventListener("click", async () => {
    openModal("modalWhatsApp");
    const st = await refreshWaStatus(false);
    if (st.connected) {
      loadWaContacts("");
    }
  });

  document.getElementById("btnWaConnect").addEventListener("click", async () => {
    waStatusText.textContent = "Status: Starting Chrome WhatsApp Web bridge...";
    const res = await fetch("/api/whatsapp/connect", { method: "POST" });
    const st = await res.json();
    renderWaState(st);
    if (st.state === "qr_required" && !waPollTimer) {
      waPollTimer = setInterval(async () => {
        if (modalWhatsApp.classList.contains("hidden")) {
          clearInterval(waPollTimer);
          waPollTimer = null;
          return;
        }
        await refreshWaStatus(false);
      }, 2500);
    }
  });

  document.getElementById("btnWaDisconnect").addEventListener("click", async () => {
    if (waPollTimer) {
      clearInterval(waPollTimer);
      waPollTimer = null;
    }
    const res = await fetch("/api/whatsapp/disconnect", { method: "POST" });
    renderWaState(await res.json());
  });

  document.getElementById("btnWaSearch").addEventListener("click", () => {
    loadWaContacts(document.getElementById("waSearchInput").value.trim());
  });

  // --- EMAIL & SELF-CONFIG MODAL ---
  const emailConfigStatus = document.getElementById("emailConfigStatus");
  const inputEmailAddr = document.getElementById("inputEmailAddr");
  const inputEmailPass = document.getElementById("inputEmailPass");
  const inputImapHost = document.getElementById("inputImapHost");
  const inputSmtpHost = document.getElementById("inputSmtpHost");
  const providerKeysSummary = document.getElementById("providerKeysSummary");

  async function loadIntegrationsConfig() {
    const res = await fetch("/api/config/integrations");
    const data = await res.json();
    const em = data.email || {};
    inputEmailAddr.value = em.address || "";
    inputEmailPass.value = "";
    inputEmailPass.placeholder = em.password_configured
      ? `Configured (${em.password_masked}) — leave blank to keep`
      : "16-char Gmail / mail App Password";
    inputImapHost.value = em.imap_host || "imap.gmail.com";
    inputSmtpHost.value = em.smtp_host || "smtp.gmail.com";

    if (em.address && em.password_configured) {
      emailConfigStatus.textContent = `Configured: ${em.address} (${em.imap_host})`;
    } else if (em.address) {
      emailConfigStatus.textContent = `Address saved (${em.address}) — App Password needed for IMAP/SMTP`;
    } else {
      emailConfigStatus.textContent = "Email not configured yet.";
    }
    const prov = data.providers || {};
    providerKeysSummary.textContent = `Providers: Gemini ${prov.gemini_configured ? "READY (" + prov.gemini_masked + ")" : "MISSING"} | NVIDIA ${prov.nvidia_configured ? "READY (" + prov.nvidia_masked + ")" : "MISSING"} | Whisper: ${data.whisper_model || "base"}`;
  }

  document.getElementById("btnOpenIntegrations").addEventListener("click", async () => {
    openModal("modalIntegrations");
    await loadIntegrationsConfig();
  });

  document.getElementById("emailConfigForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    emailConfigStatus.textContent = "Saving & checking configuration...";
    const res = await fetch("/api/config/email", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        email_address: inputEmailAddr.value.trim(),
        app_password: inputEmailPass.value,
        imap_host: inputImapHost.value.trim(),
        smtp_host: inputSmtpHost.value.trim(),
        verify_connection: true,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      emailConfigStatus.textContent = `Error: ${data.detail || "Could not save email"}`;
      return;
    }
    await loadIntegrationsConfig();
    if (data.verified) {
      emailConfigStatus.textContent = data.verified.ok
        ? `Saved & Verified IMAP login for ${data.email.address}`
        : `Saved, but IMAP login failed: ${data.verified.error}`;
    }
  });

  document.getElementById("btnVerifyEmail").addEventListener("click", async () => {
    emailConfigStatus.textContent = "Testing IMAP connection...";
    const res = await fetch("/api/config/email/verify", { method: "POST" });
    const data = await res.json();
    emailConfigStatus.textContent = data.ok
      ? `IMAP verified for ${data.address} (${data.imap_host})`
      : `Verification failed: ${data.error || "Unknown error"}`;
  });

  // --- MULTI-AGENT ORCHESTRATOR MODAL ---
  async function loadAgentRuns() {
    const list = document.getElementById("agentRunsList");
    const sumEl = document.getElementById("agentLiveSummary");
    if (!list) return;
    const data = await fetch("/api/orchestrator/runs?limit=12").then((r) => r.json()).catch(() => ({ runs: [] }));
    const runs = data.runs || [];
    if (sumEl) {
      const active = runs.filter((r) => r.status === "running").length;
      sumEl.textContent = runs.length ? `${runs.length} recent run(s) · ${active} active` : "No active orchestration runs.";
    }
    list.innerHTML = "";
    if (!runs.length) {
      list.innerHTML = '<p class="muted small">Launch a DAG run above or ask Paradox to run a parallel workflow.</p>';
      return;
    }
    runs.forEach((run) => {
      const card = document.createElement("div");
      card.className = "dag-card";
      const workerHtml = Object.values(run.workers || {}).map((w) => {
        const st = esc(w.status || (w.ok ? "done" : "failed"));
        const tools = (w.tools_used || []).length;
        return `<span class="dag-worker ${st}">${esc(w.role || w.id)} · ${st} (${tools} tools)</span>`;
      }).join("");
      card.innerHTML = `
        <div class="dag-head">
          <strong>${esc(run.goal)}</strong>
          <span class="badge">${esc(run.status)} · ${esc(run.elapsed_ms || 0)} ms</span>
        </div>
        <div class="dag-waves">${workerHtml}</div>
        ${run.synthesis ? `<div class="model-desc">${esc(run.synthesis.slice(0, 260))}</div>` : ""}
        ${run.verifier_notes ? `<div class="model-desc"><strong>Verifier:</strong> ${esc(run.verifier_notes.slice(0, 200))}</div>` : ""}
        <div class="btn-group">
          ${run.status === "running" ? `<button class="hud-btn btn-steer">Steer</button><button class="hud-btn hud-btn-danger btn-cancel-run">Cancel</button>` : ""}
        </div>
      `;
      const btnSteer = card.querySelector(".btn-steer");
      if (btnSteer) {
        btnSteer.addEventListener("click", async () => {
          const note = prompt("Send live steering note to active run:");
          if (note && note.trim()) {
            await fetch(`/api/orchestrator/runs/${encodeURIComponent(run.run_id)}/steer`, {
              method: "POST",
              headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ directive: note.trim() }),
            });
            showToast("Steering directive sent");
          }
        });
      }
      const btnCancel = card.querySelector(".btn-cancel-run");
      if (btnCancel) {
        btnCancel.addEventListener("click", async () => {
          await fetch(`/api/orchestrator/runs/${encodeURIComponent(run.run_id)}/cancel`, { method: "POST" });
          loadAgentRuns();
        });
      }
      list.appendChild(card);
    });
  }

  const btnOpenAgents = document.getElementById("btnOpenAgents");
  if (btnOpenAgents) {
    btnOpenAgents.addEventListener("click", () => {
      openModal("modalAgents");
      loadAgentRuns();
    });
  }
  const btnRefreshAgents = document.getElementById("btnRefreshAgents");
  if (btnRefreshAgents) btnRefreshAgents.addEventListener("click", () => loadAgentRuns());

  const agentLaunchForm = document.getElementById("agentLaunchForm");
  if (agentLaunchForm) {
    agentLaunchForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const goal = (document.getElementById("agentGoalInput").value || "").trim();
      if (!goal) return;
      const verify = Boolean(document.getElementById("agentVerifyToggle").checked);
      const btn = document.getElementById("btnLaunchAgentRun");
      btn.disabled = true;
      btn.textContent = "Running...";
      try {
        await fetch("/api/orchestrator/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            goal,
            synthesize: true,
            verify,
            workers: [
              { id: "analyze", role: "Systems Analyst", task: `Analyze the task carefully and list concrete findings: ${goal}` },
              { id: "risk", role: "Security & Edge Cases", task: `Identify risks, edge cases, and verification checks for: ${goal}` },
              { id: "plan", role: "Execution Planner", task: "Combine upstream findings into a concise prioritized action plan.", depends_on: ["analyze", "risk"] },
            ],
          }),
        });
        document.getElementById("agentGoalInput").value = "";
        await loadAgentRuns();
      } catch (err) {
        showError(err.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Run 3-agent DAG";
      }
    });
  }

  const btnRunEvals = document.getElementById("btnRunEvals");
  if (btnRunEvals) {
    btnRunEvals.addEventListener("click", async () => {
      btnRunEvals.disabled = true;
      btnRunEvals.textContent = "Running...";
      try {
        const res = await fetch("/api/evals/run", { method: "POST" }).then((r) => r.json());
        if (res.ok && res.report) {
          const box = document.getElementById("evalSummaryBox");
          if (box) {
            box.classList.remove("hidden");
            const rp = res.report;
            box.textContent = `Eval pass rate: ${Math.round((rp.overall_score || 0) * 100)}% (${rp.passed}/${rp.total}) · Frame-delta skip: ${Math.round(((rp.benchmarks || {}).frame_delta_skip_rate || 0) * 100)}% · Context compression: ${Math.round(((rp.benchmarks || {}).context_savings_rate || 0) * 100)}% · DAG speedup: ${((rp.benchmarks || {}).dag_parallel_speedup || 1).toFixed(2)}x`;
          }
          showToast("Eval suite completed");
        }
      } catch (err) {
        showError("Eval run failed: " + err.message);
      } finally {
        btnRunEvals.disabled = false;
        btnRunEvals.textContent = "Run evals";
      }
    });
  }

  // Bind instant pointer-down press feedback across workspace controls
  if (Fluid) Fluid.bindPressFeedback(document);

  // Boot
  Promise.all([
    loadSettings(),
    loadHistory(),
    fetch("/api/telemetry").then((r) => r.json()).then(renderTelemetry),
    fetch("/api/vision/stream-stats").then((r) => r.json()).then((d) => renderDeltaStats(d.stats)).catch(() => {}),
  ]);
})();

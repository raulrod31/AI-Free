(() => {
  "use strict";

  const FRAME_MAGIC = 0x52;
  const FMT_MIME = {
    1: "image/jpeg",
    2: "image/webp",
    3: "image/png",
  };

  // DOM elements
  const loginView = document.getElementById("login-view");
  const desktopView = document.getElementById("desktop-view");
  const loginForm = document.getElementById("login-form");
  const passwordInput = document.getElementById("password-input");
  const togglePwBtn = document.getElementById("toggle-pw-btn");
  const loginBtn = document.getElementById("login-btn");
  const loginError = document.getElementById("login-error");
  const demoBadgeLogin = document.getElementById("demo-badge-login");
  const demoPill = document.getElementById("demo-pill");

  const toolbar = document.getElementById("toolbar");
  const collapseTbBtn = document.getElementById("collapse-tb-btn");
  const revealTbBtn = document.getElementById("reveal-tb-btn");
  const statusDot = document.getElementById("status-dot");
  const statsPill = document.getElementById("stats-pill");

  const fullscreenBtn = document.getElementById("fullscreen-btn");
  const keysBtn = document.getElementById("keys-btn");
  const clipboardBtn = document.getElementById("clipboard-btn");
  const settingsBtn = document.getElementById("settings-btn");
  const pointerLockBtn = document.getElementById("pointer-lock-btn");
  const lockPcBtn = document.getElementById("lock-pc-btn");
  const logoutBtn = document.getElementById("logout-btn");

  const keysPanel = document.getElementById("keys-panel");
  const clipboardPanel = document.getElementById("clipboard-panel");
  const settingsPanel = document.getElementById("settings-panel");

  const monitorSelect = document.getElementById("monitor-select");
  const qualityRange = document.getElementById("quality-range");
  const qualityVal = document.getElementById("quality-val");
  const fpsSelect = document.getElementById("fps-select");
  const scaleSelect = document.getElementById("scale-select");
  const fmtSelect = document.getElementById("fmt-select");
  const viewModeSelect = document.getElementById("view-mode-select");

  const clipboardText = document.getElementById("clipboard-text");
  const clipPullBtn = document.getElementById("clip-pull-btn");
  const clipSendBtn = document.getElementById("clip-send-btn");
  const clipPasteBtn = document.getElementById("clip-paste-btn");

  const typeTextInput = document.getElementById("type-text-input");
  const typeTextBtn = document.getElementById("type-text-btn");
  const releaseKeysBtn = document.getElementById("release-keys-btn");

  const toastEl = document.getElementById("toast");
  const reconnectBanner = document.getElementById("reconnect-banner");
  const reconnectMsg = document.getElementById("reconnect-msg");
  const reconnectNowBtn = document.getElementById("reconnect-now-btn");

  const viewport = document.getElementById("viewport");
  const canvas = document.getElementById("screen-canvas");
  const ctx = canvas.getContext("2d", { alpha: false });

  // Runtime state
  let ws = null;
  let connected = false;
  let intentionallyClosed = false;
  let reconnectTimer = null;
  let reconnectDelay = 1000;
  let pingTimer = null;
  let statsTimer = null;
  let toastTimer = null;

  let remoteWidth = 1280;
  let remoteHeight = 720;
  let viewMode = "fit"; // "fit" | "native"
  let drawRect = { x: 0, y: 0, w: 1280, h: 720 }; // In CSS pixels relative to canvas

  let framesThisSecond = 0;
  let bytesThisSecond = 0;
  let lastRttMs = null;
  let decodingFrame = false;
  let pendingFrameData = null;

  const heldKeys = new Set();
  const stickyMods = new Set();

  // Mouse move coalescing
  let pendingMouseMove = null;
  let mouseRafScheduled = false;

  // Helpers
  function showToast(message, durationMs = 2400) {
    toastEl.textContent = message;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.hidden = true;
    }, durationMs);
  }

  function setStatus(state) {
    statusDot.className = `dot dot-${state}`;
  }

  function sendJson(obj) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj));
    }
  }

  function isTypingInLocalUi() {
    const el = document.activeElement;
    if (!el) return false;
    const tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
  }

  function closeAllPopovers(except = null) {
    for (const panel of [keysPanel, clipboardPanel, settingsPanel]) {
      if (panel !== except) panel.hidden = true;
    }
    keysBtn.classList.toggle("active", !keysPanel.hidden);
    clipboardBtn.classList.toggle("active", !clipboardPanel.hidden);
    settingsBtn.classList.toggle("active", !settingsPanel.hidden);
  }

  function togglePopover(panel) {
    const willOpen = panel.hidden;
    closeAllPopovers(willOpen ? panel : null);
    panel.hidden = !willOpen;
    keysBtn.classList.toggle("active", !keysPanel.hidden);
    clipboardBtn.classList.toggle("active", !clipboardPanel.hidden);
    settingsBtn.classList.toggle("active", !settingsPanel.hidden);
    if (!willOpen) {
      canvas.focus();
    }
  }

  // Canvas layout & coordinate math
  function resizeCanvas() {
    const dpr = window.devicePixelRatio || 1;
    if (viewMode === "fit") {
      canvas.classList.add("fit");
      const cw = Math.max(1, viewport.clientWidth);
      const ch = Math.max(1, viewport.clientHeight);
      canvas.style.width = `${cw}px`;
      canvas.style.height = `${ch}px`;
      canvas.width = Math.round(cw * dpr);
      canvas.height = Math.round(ch * dpr);

      const scale = Math.min(cw / remoteWidth, ch / remoteHeight);
      const dw = remoteWidth * scale;
      const dh = remoteHeight * scale;
      drawRect = {
        x: (cw - dw) / 2,
        y: (ch - dh) / 2,
        w: dw,
        h: dh,
      };
    } else {
      canvas.classList.remove("fit");
      canvas.style.width = `${remoteWidth}px`;
      canvas.style.height = `${remoteHeight}px`;
      canvas.width = remoteWidth;
      canvas.height = remoteHeight;
      drawRect = { x: 0, y: 0, w: remoteWidth, h: remoteHeight };
    }
  }

  function clientToNormalized(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    const cx = clientX - rect.left;
    const cy = clientY - rect.top;
    const nx = (cx - drawRect.x) / Math.max(1, drawRect.w);
    const ny = (cy - drawRect.y) / Math.max(1, drawRect.h);
    return {
      nx: Math.max(0, Math.min(1, nx)),
      ny: Math.max(0, Math.min(1, ny)),
    };
  }

  // Binary frame decoding (off-main-thread via createImageBitmap)
  async function handleBinaryFrame(arrayBuffer) {
    if (decodingFrame) {
      // Keep only the newest frame if decoding is busy
      pendingFrameData = arrayBuffer;
      return;
    }
    decodingFrame = true;
    let current = arrayBuffer;

    while (current) {
      pendingFrameData = null;
      bytesThisSecond += current.byteLength;

      if (current.byteLength >= 16) {
        const view = new DataView(current);
        const magic = view.getUint8(0);
        if (magic === FRAME_MAGIC) {
          const fmt = view.getUint8(1);
          const width = view.getUint16(4, false);
          const height = view.getUint16(6, false);
          const seq = view.getUint32(8, false);
          const mime = FMT_MIME[fmt] || "image/jpeg";

          if (width !== remoteWidth || height !== remoteHeight) {
            remoteWidth = width;
            remoteHeight = height;
            resizeCanvas();
          }

          const blob = new Blob([new Uint8Array(current, 16)], { type: mime });
          try {
            const bitmap = await createImageBitmap(blob);
            const dpr = viewMode === "fit" ? (window.devicePixelRatio || 1) : 1;

            ctx.fillStyle = "#05070c";
            ctx.fillRect(0, 0, canvas.width, canvas.height);
            ctx.imageSmoothingEnabled = true;
            ctx.imageSmoothingQuality = "high";
            ctx.drawImage(
              bitmap,
              drawRect.x * dpr,
              drawRect.y * dpr,
              drawRect.w * dpr,
              drawRect.h * dpr
            );
            bitmap.close();
            framesThisSecond += 1;
          } catch (err) {
            console.warn("Frame decode error:", err);
          }

          sendJson({ type: "ack", seq });
        }
      }

      current = pendingFrameData;
    }

    decodingFrame = false;
  }

  // WebSocket session management
  function connectWebSocket() {
    clearTimeout(reconnectTimer);
    if (ws) {
      try {
        ws.close();
      } catch (_) {}
      ws = null;
    }

    intentionallyClosed = false;
    setStatus("connecting");
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    ws = new WebSocket(`${proto}//${location.host}/ws`);
    ws.binaryType = "arraybuffer";

    ws.onopen = () => {
      connected = true;
      reconnectDelay = 1000;
      reconnectBanner.hidden = true;
      setStatus("connected");
      resizeCanvas();
      canvas.focus();

      clearInterval(pingTimer);
      pingTimer = setInterval(() => {
        sendJson({ type: "ping", t: performance.now() });
      }, 2000);

      clearInterval(statsTimer);
      statsTimer = setInterval(() => {
        const kbps = Math.round(bytesThisSecond / 1024);
        const rttStr = lastRttMs !== null ? `${Math.round(lastRttMs)} ms` : "-- ms";
        statsPill.textContent = `${framesThisSecond} fps · ${rttStr} · ${kbps} KB/s · ${remoteWidth}×${remoteHeight}`;
        framesThisSecond = 0;
        bytesThisSecond = 0;
      }, 1000);
    };

    ws.onmessage = (event) => {
      if (event.data instanceof ArrayBuffer) {
        handleBinaryFrame(event.data);
        return;
      }
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (_) {
        return;
      }

      if (msg.type === "hello") {
        demoPill.hidden = !msg.demo;
        populateMonitors(msg.monitors || [], msg.active_monitor);
        if (msg.fps) fpsSelect.value = String(msg.fps);
        if (msg.quality) {
          qualityRange.value = String(msg.quality);
          qualityVal.textContent = String(msg.quality);
        }
        if (msg.scale) scaleSelect.value = String(msg.scale);
        if (msg.fmt) fmtSelect.value = msg.fmt;
      } else if (msg.type === "pong") {
        lastRttMs = performance.now() - Number(msg.t || 0);
      } else if (msg.type === "clipboard") {
        clipboardText.value = msg.text || "";
        if (navigator.clipboard && msg.text) {
          navigator.clipboard.writeText(msg.text).catch(() => {});
        }
        showToast("Pulled clipboard from home PC.");
      } else if (msg.type === "notice") {
        showToast(msg.message || "");
      }
    };

    ws.onclose = (ev) => {
      connected = false;
      clearInterval(pingTimer);
      clearInterval(statsTimer);
      heldKeys.clear();
      setStatus("disconnected");

      if (intentionallyClosed) return;

      if (ev.code === 4000) {
        reconnectMsg.textContent = "Disconnected: replaced by another session.";
        reconnectBanner.hidden = false;
        return;
      }

      reconnectMsg.textContent = `Connection lost. Retrying in ${Math.round(reconnectDelay / 1000)}s…`;
      reconnectBanner.hidden = false;
      reconnectTimer = setTimeout(() => {
        connectWebSocket();
      }, reconnectDelay);
      reconnectDelay = Math.min(reconnectDelay * 1.6, 10000);
    };

    ws.onerror = () => {
      // onclose handles retry
    };
  }

  function populateMonitors(monitors, activeIdx) {
    monitorSelect.innerHTML = "";
    for (const m of monitors) {
      const opt = document.createElement("option");
      opt.value = String(m.index);
      opt.textContent = `${m.label} (${m.width}×${m.height})`;
      if (m.index === activeIdx) opt.selected = true;
      monitorSelect.appendChild(opt);
    }
  }

  // Input capture: Mouse
  function flushMouseMove() {
    mouseRafScheduled = false;
    if (!pendingMouseMove || !connected) return;
    sendJson({ type: "mouse_move", nx: pendingMouseMove.nx, ny: pendingMouseMove.ny });
    pendingMouseMove = null;
  }

  canvas.addEventListener("mousemove", (e) => {
    if (!connected) return;
    if (document.pointerLockElement === canvas) {
      if (e.movementX !== 0 || e.movementY !== 0) {
        sendJson({ type: "mouse_move_rel", dx: e.movementX, dy: e.movementY });
      }
      return;
    }
    pendingMouseMove = clientToNormalized(e.clientX, e.clientY);
    if (!mouseRafScheduled) {
      mouseRafScheduled = true;
      requestAnimationFrame(flushMouseMove);
    }
  });

  canvas.addEventListener("mousedown", (e) => {
    if (!connected) return;
    e.preventDefault();
    closeAllPopovers();
    canvas.focus();

    if (document.pointerLockElement !== canvas) {
      const pos = clientToNormalized(e.clientX, e.clientY);
      sendJson({ type: "mouse_move", nx: pos.nx, ny: pos.ny });
    }
    sendJson({ type: "mouse_button", button: e.button, down: true });
  });

  window.addEventListener("mouseup", (e) => {
    if (!connected) return;
    if (e.target === canvas || document.pointerLockElement === canvas) {
      e.preventDefault();
      sendJson({ type: "mouse_button", button: e.button, down: false });
    }
  });

  canvas.addEventListener("contextmenu", (e) => e.preventDefault());

  canvas.addEventListener(
    "wheel",
    (e) => {
      if (!connected) return;
      e.preventDefault();
      // Normalize wheel delta to Windows WHEEL_DELTA units (~120 per notch)
      let scale = 1.2;
      if (e.deltaMode === 1) scale = 40; // lines
      else if (e.deltaMode === 2) scale = 360; // pages
      const dx = Math.round(e.deltaX * scale);
      const dy = Math.round(e.deltaY * scale);
      if (dx !== 0 || dy !== 0) {
        sendJson({ type: "mouse_wheel", dx, dy });
      }
    },
    { passive: false }
  );

  // Input capture: Real Physical Keyboard
  window.addEventListener(
    "keydown",
    (e) => {
      if (!connected || desktopView.hidden || isTypingInLocalUi()) return;
      if (!e.code) return;

      e.preventDefault();
      e.stopPropagation();

      heldKeys.add(e.code);
      sendJson({ type: "key", code: e.code, down: true });
    },
    { capture: true }
  );

  window.addEventListener(
    "keyup",
    (e) => {
      if (!connected || desktopView.hidden || isTypingInLocalUi()) return;
      if (!e.code) return;

      e.preventDefault();
      e.stopPropagation();

      heldKeys.delete(e.code);
      sendJson({ type: "key", code: e.code, down: false });
    },
    { capture: true }
  );

  // Release held keys when browser loses focus so Ctrl/Alt/Shift never get stuck
  function releaseAllRemoteKeys() {
    if (!connected) return;
    heldKeys.clear();
    stickyMods.clear();
    document.querySelectorAll(".sticky-btn.held").forEach((b) => b.classList.remove("held"));
    sendJson({ type: "release_keys" });
  }

  window.addEventListener("blur", releaseAllRemoteKeys);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) releaseAllRemoteKeys();
  });

  // Fullscreen + Keyboard Lock API (Chrome/Edge)
  async function toggleFullscreen() {
    try {
      if (!document.fullscreenElement) {
        await document.documentElement.requestFullscreen();
        if (navigator.keyboard && typeof navigator.keyboard.lock === "function") {
          try {
            await navigator.keyboard.lock();
            showToast("Fullscreen + Keyboard Lock active (hold Esc to exit).");
          } catch (_) {
            showToast("Fullscreen active.");
          }
        }
      } else {
        if (navigator.keyboard && typeof navigator.keyboard.unlock === "function") {
          navigator.keyboard.unlock();
        }
        await document.exitFullscreen();
      }
    } catch (err) {
      showToast("Fullscreen request blocked by browser.");
    }
  }

  document.addEventListener("fullscreenchange", () => {
    const isFs = Boolean(document.fullscreenElement);
    fullscreenBtn.classList.toggle("active", isFs);
    if (!isFs && navigator.keyboard && typeof navigator.keyboard.unlock === "function") {
      navigator.keyboard.unlock();
    }
    setTimeout(resizeCanvas, 50);
  });

  // Pointer Lock (Relative Mouse)
  pointerLockBtn.addEventListener("click", () => {
    if (document.pointerLockElement === canvas) {
      document.exitPointerLock();
    } else if (canvas.requestPointerLock) {
      canvas.requestPointerLock();
    }
  });

  document.addEventListener("pointerlockchange", () => {
    const locked = document.pointerLockElement === canvas;
    pointerLockBtn.classList.toggle("active", locked);
    showToast(locked ? "Relative mouse locked (press Esc to release)." : "Relative mouse released.");
  });

  // Toolbar & Popovers
  fullscreenBtn.addEventListener("click", toggleFullscreen);
  keysBtn.addEventListener("click", () => togglePopover(keysPanel));
  clipboardBtn.addEventListener("click", () => togglePopover(clipboardPanel));
  settingsBtn.addEventListener("click", () => togglePopover(settingsPanel));

  document.querySelectorAll(".close-popover").forEach((btn) => {
    btn.addEventListener("click", () => closeAllPopovers());
  });

  collapseTbBtn.addEventListener("click", () => {
    closeAllPopovers();
    toolbar.hidden = true;
    revealTbBtn.hidden = false;
    canvas.focus();
  });

  revealTbBtn.addEventListener("click", () => {
    toolbar.hidden = false;
    revealTbBtn.hidden = true;
  });

  lockPcBtn.addEventListener("click", () => {
    sendJson({ type: "lock_pc" });
  });

  reconnectNowBtn.addEventListener("click", () => {
    reconnectDelay = 1000;
    connectWebSocket();
  });

  // Special keys actions
  document.querySelectorAll(".key-btn[data-combo]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const codes = btn.dataset.combo.split(",").filter(Boolean);
      sendJson({ type: "key_combo", codes });
      canvas.focus();
    });
  });

  document.querySelectorAll(".sticky-btn[data-sticky]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const code = btn.dataset.sticky;
      if (stickyMods.has(code)) {
        stickyMods.delete(code);
        btn.classList.remove("held");
        sendJson({ type: "key", code, down: false });
      } else {
        stickyMods.add(code);
        btn.classList.add("held");
        sendJson({ type: "key", code, down: true });
      }
      canvas.focus();
    });
  });

  releaseKeysBtn.addEventListener("click", () => {
    releaseAllRemoteKeys();
    showToast("Released all held keys.");
    canvas.focus();
  });

  typeTextBtn.addEventListener("click", () => {
    const text = typeTextInput.value;
    if (!text) return;
    sendJson({ type: "type_text", text });
    typeTextInput.value = "";
    showToast("Typed text on home PC.");
    canvas.focus();
  });

  typeTextInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      typeTextBtn.click();
    }
  });

  // Clipboard actions
  clipPullBtn.addEventListener("click", () => sendJson({ type: "clipboard_get" }));
  clipSendBtn.addEventListener("click", () => {
    sendJson({ type: "clipboard_set", text: clipboardText.value, paste: false });
  });
  clipPasteBtn.addEventListener("click", () => {
    sendJson({ type: "clipboard_set", text: clipboardText.value, paste: true });
    closeAllPopovers();
    canvas.focus();
  });

  // Display & Stream settings
  function pushStreamConfig() {
    sendJson({
      type: "config",
      monitor: Number(monitorSelect.value || 1),
      quality: Number(qualityRange.value || 70),
      fps: Number(fpsSelect.value || 24),
      scale: Number(scaleSelect.value || 1.0),
      fmt: fmtSelect.value || "jpeg",
    });
  }

  monitorSelect.addEventListener("change", pushStreamConfig);
  fpsSelect.addEventListener("change", pushStreamConfig);
  scaleSelect.addEventListener("change", pushStreamConfig);
  fmtSelect.addEventListener("change", pushStreamConfig);
  qualityRange.addEventListener("input", () => {
    qualityVal.textContent = qualityRange.value;
  });
  qualityRange.addEventListener("change", pushStreamConfig);

  viewModeSelect.addEventListener("change", () => {
    viewMode = viewModeSelect.value;
    viewport.classList.toggle("mode-fit", viewMode === "fit");
    viewport.classList.toggle("mode-native", viewMode === "native");
    resizeCanvas();
  });

  window.addEventListener("resize", resizeCanvas);

  // Auth / Login Flow
  togglePwBtn.addEventListener("click", () => {
    passwordInput.type = passwordInput.type === "password" ? "text" : "password";
  });

  function enterDesktop() {
    loginView.hidden = true;
    desktopView.hidden = false;
    resizeCanvas();
    connectWebSocket();
  }

  loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    loginError.hidden = true;
    loginBtn.disabled = true;

    try {
      const res = await fetch("/api/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ password: passwordInput.value }),
      });
      const data = await res.json();
      if (!res.ok || !data.ok) {
        loginError.textContent = data.error || "Login failed.";
        loginError.hidden = false;
        passwordInput.select();
        return;
      }
      passwordInput.value = "";
      enterDesktop();
    } catch (_) {
      loginError.textContent = "Unable to reach host server.";
      loginError.hidden = false;
    } finally {
      loginBtn.disabled = false;
    }
  });

  logoutBtn.addEventListener("click", async () => {
    intentionallyClosed = true;
    clearTimeout(reconnectTimer);
    releaseAllRemoteKeys();
    if (ws) ws.close();
    await fetch("/api/logout", { method: "POST" }).catch(() => {});
    desktopView.hidden = true;
    loginView.hidden = false;
    passwordInput.focus();
  });

  // Boot: check existing session cookie
  async function init() {
    try {
      const res = await fetch("/api/status");
      const data = await res.json();
      if (data.demo) {
        demoBadgeLogin.hidden = false;
        demoPill.hidden = false;
      }
      if (data.authenticated) {
        enterDesktop();
      } else {
        loginView.hidden = false;
        passwordInput.focus();
      }
    } catch (_) {
      loginView.hidden = false;
    }
  }

  init();
})();

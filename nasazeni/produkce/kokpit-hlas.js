/* Živý hlasový kokpit a Proactive Video pro firma.polarita.cz (M-05).
 * Přísně CSP-kompatibilní deferred skript: žádné externí knihovny, žádný inline JS,
 * pouze bezpečné DOM API (createElement / textContent). Komunikuje výhradně přes
 * jednorázový ephemeral token (uses: 1) z POST /api/hlas/token a všechny akce směruje
 * přes serverovou bránu POST /api/hlas/tool (polarita-agent-brana -> Decisions).
 */
(() => {
  "use strict";

  const currentScript = document.currentScript;

  const PERSONAS = {
    "3602": {
      id: "3602",
      name: "Anna Sedláčková",
      role: "sekretářka",
      title: "3602 Anna Sedláčková (sekretářka)",
      voiceName: "Aoede",
    },
    "3101": {
      id: "3101",
      name: "Marek Kovář",
      role: "CEO",
      title: "3101 Marek Kovář (CEO)",
      voiceName: "Charon",
    },
  };

  const MAX_TOOL_RESPONSE_BYTES = 7500;
  const VIDEO_MAX_WIDTH = 640;
  const VIDEO_JPEG_QUALITY = 0.65;
  const VIDEO_INTERVAL_MS = 1000;

  function trimTrailingSlash(url) {
    if (!url || url === "/") return url || "/api/hlas";
    return url.replace(/\/+$/, "");
  }

  function isSafeHref(url) {
    return typeof url === "string" && /^(\/(?!\/)|https?:\/\/)/i.test(url.trim());
  }

  function resolveConfig() {
    const hostContainer =
      document.getElementById("kokpit-hlas-root") ||
      document.querySelector("[data-kokpit-hlas]");
    const existingOverlay =
      document.getElementById("hlas-overlay") ||
      document.getElementById("kokpit-hlas-overlay");
    const existingTrigger =
      document.getElementById("kokpit-hlas-open") ||
      document.querySelector("[data-kokpit-hlas-open]");

    const rawApiBase =
      hostContainer?.dataset?.apiBase ||
      existingOverlay?.dataset?.apiBase ||
      existingTrigger?.dataset?.apiBase ||
      currentScript?.dataset?.apiBase ||
      "/api/hlas";

    let defaultWorkletUrl = "/kokpit-hlas-worklet.js";
    if (currentScript && currentScript.src) {
      try {
        const parsed = new URL(currentScript.src, window.location.href);
        parsed.pathname = parsed.pathname.replace(
          /kokpit-hlas\.js$/,
          "kokpit-hlas-worklet.js"
        );
        defaultWorkletUrl = parsed.pathname + parsed.search;
      } catch {
        defaultWorkletUrl = "/kokpit-hlas-worklet.js";
      }
    }

    const workletUrl =
      hostContainer?.dataset?.workletUrl ||
      existingOverlay?.dataset?.workletUrl ||
      currentScript?.dataset?.workletUrl ||
      defaultWorkletUrl;

    const decisionsUrl =
      hostContainer?.dataset?.decisionsUrl ||
      existingOverlay?.dataset?.decisionsUrl ||
      currentScript?.dataset?.decisionsUrl ||
      "";

    return {
      hostContainer,
      existingOverlay,
      existingTrigger,
      apiBase: trimTrailingSlash(rawApiBase),
      workletUrl,
      decisionsUrl,
    };
  }

  function el(tag, styleText, text) {
    const node = document.createElement(tag);
    if (styleText) node.style.cssText = styleText;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function arrayBufferToBase64(buffer) {
    const bytes = new Uint8Array(buffer);
    const chunkSize = 0x4000;
    const parts = [];
    for (let i = 0; i < bytes.length; i += chunkSize) {
      const slice = bytes.subarray(i, Math.min(i + chunkSize, bytes.length));
      parts.push(String.fromCharCode.apply(null, slice));
    }
    return btoa(parts.join(""));
  }

  function base64ToArrayBuffer(b64) {
    const bin = atob(b64);
    const bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) {
      bytes[i] = bin.charCodeAt(i);
    }
    return bytes.buffer;
  }

  function sanitizeZdrSetup(setupObj) {
    if (!setupObj || typeof setupObj !== "object") return setupObj;
    const copy = { ...setupObj };
    delete copy.sessionResumption;
    delete copy.session_resumption;
    delete copy.sessionResumptionConfig;
    return copy;
  }

  function boundToolPayload(toolName, result) {
    const wrapped =
      result && typeof result === "object" && !Array.isArray(result)
        ? { ...result }
        : { result };
    const encoder = new TextEncoder();
    const raw = JSON.stringify(wrapped);
    const bytes = encoder.encode(raw);
    if (bytes.length <= MAX_TOOL_RESPONSE_BYTES) return wrapped;
    const decoder = new TextDecoder("utf-8", { fatal: false });
    const preview = decoder.decode(bytes.subarray(0, MAX_TOOL_RESPONSE_BYTES - 300));
    return {
      truncated: true,
      tool: toolName,
      original_bytes: bytes.length,
      summary_preview: preview,
    };
  }

  function parseDirectToolCommand(rawInput) {
    const trimmed = rawInput.trim();
    if (!trimmed) return null;

    if (trimmed.startsWith("/tool ")) {
      const rest = trimmed.slice(6).trim();
      const spaceIdx = rest.search(/\s/);
      if (spaceIdx === -1) {
        return { name: rest, args: {} };
      }
      const name = rest.slice(0, spaceIdx).trim();
      const jsonText = rest.slice(spaceIdx + 1).trim();
      if (!jsonText) return { name, args: {} };
      try {
        const parsed = JSON.parse(jsonText);
        return { name, args: parsed && typeof parsed === "object" ? parsed : { value: parsed } };
      } catch {
        return { name, args: { query: jsonText } };
      }
    }

    if (trimmed.startsWith("{")) {
      try {
        const parsed = JSON.parse(trimmed);
        if (parsed && typeof parsed.name === "string") {
          return {
            name: parsed.name,
            args: parsed.args && typeof parsed.args === "object" ? parsed.args : {},
          };
        }
      } catch {
        // Pokračuj na heuristiku níže
      }
    }

    const caseMatch = trimmed.match(/POL-\d{4}-\d{5}/i);
    if (caseMatch) {
      return {
        name: "spisy.search_ids",
        args: { query: caseMatch[0].toUpperCase(), validate_only: true },
      };
    }

    if (/reviz|lhůt|lhut|term[ií]n|kalibrac/i.test(trimmed)) {
      return {
        name: "lhutnik.search_deadlines",
        args: { query: trimmed, validate_only: true },
      };
    }

    return {
      name: "spisy.search_ids",
      args: { query: trimmed, validate_only: true },
    };
  }

  function init() {
    const cfg = resolveConfig();

    const state = {
      persona: "3602",
      status: "idle", // idle | connecting | connected | listening | speaking | interrupted | error
      active: false,
      micAvailable: false,
      micMuted: false,
      speakerPlaying: false,
      cameraActive: false,
      cameraFrames: 0,
      ws: null,
      audioCtx: null,
      micStream: null,
      micSource: null,
      micNode: null,
      silentSink: null,
      speakerNode: null,
      videoStream: null,
      videoTimer: null,
      turnStartedAt: 0,
      lastTurnLatencyMs: null,
      currentUserBubble: null,
      currentAssistantBubble: null,
      currentAssistantHasOutputTx: false,
    };

    // 1. Spouštěcí tlačítko v Kokpitu
    let triggerBtn = cfg.existingTrigger;
    if (!triggerBtn) {
      triggerBtn = el(
        "button",
        "display:inline-flex;align-items:center;gap:8px;padding:9px 15px;border-radius:9px;" +
          "border:0;background:linear-gradient(135deg,#0b5fff 0%,#1e3a8a 100%);color:#ffffff;" +
          "font-weight:700;font-size:14px;cursor:pointer;box-shadow:0 2px 8px rgba(11,95,255,0.28);" +
          "font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;",
        "🎙️ Mluvit s 3602 / 3101"
      );
      triggerBtn.type = "button";
      triggerBtn.id = "kokpit-hlas-open";

      const topRow = document.querySelector(".top .row");
      if (cfg.hostContainer) {
        cfg.hostContainer.append(triggerBtn);
      } else if (topRow) {
        topRow.prepend(triggerBtn);
      } else {
        triggerBtn.style.position = "fixed";
        triggerBtn.style.right = "20px";
        triggerBtn.style.bottom = "20px";
        triggerBtn.style.zIndex = "9990";
        document.body.append(triggerBtn);
      }
    }

    // 2. Modální overlay panel
    const overlay = cfg.existingOverlay || el("div");
    overlay.id = overlay.id || "kokpit-hlas-overlay";
    overlay.hidden = true;
    overlay.style.cssText =
      "position:fixed;inset:0;z-index:9999;background:rgba(15,23,42,0.58);" +
      "display:none;align-items:center;justify-content:center;padding:16px;" +
      "font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;";

    const dialog = el(
      "div",
      "width:100%;max-width:820px;max-height:92vh;background:#ffffff;color:#0f172a;" +
        "border:1px solid #dbe4ef;border-radius:14px;box-shadow:0 24px 64px rgba(15,23,42,0.32);" +
        "display:flex;flex-direction:column;overflow:hidden;"
    );
    dialog.setAttribute("role", "dialog");
    dialog.setAttribute("aria-modal", "true");
    dialog.setAttribute("aria-labelledby", "kokpit-hlas-title");

    // Hlavička dialogu
    const header = el(
      "div",
      "background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 100%);color:#ffffff;" +
        "padding:14px 18px;display:flex;justify-content:space-between;align-items:flex-start;gap:12px;"
    );
    const headerLeft = el("div", "min-width:0;");
    const titleEl = el(
      "div",
      "font-size:17px;font-weight:700;color:#ffffff;line-height:1.3;",
      "Živý hlas & Proactive Video · Kokpit Polarita"
    );
    titleEl.id = "kokpit-hlas-title";
    const subTitleEl = el(
      "div",
      "font-size:12px;color:#bfdbfe;margin-top:3px;",
      "Jednorázový ephemeral token (uses: 1) · nástroje pouze přes polarita-agent-brana -> Decisions"
    );
    headerLeft.append(titleEl, subTitleEl);

    const closeBtn = el(
      "button",
      "padding:6px 12px;border-radius:8px;border:1px solid rgba(255,255,255,0.28);" +
        "background:rgba(255,255,255,0.12);color:#ffffff;font-weight:600;font-size:13px;cursor:pointer;flex-shrink:0;",
      "Zavřít"
    );
    closeBtn.type = "button";
    header.append(headerLeft, closeBtn);

    // Ovládací lišta (persona + tlačítka hovoru + kamera)
    const controls = el(
      "div",
      "padding:12px 18px;background:#f8fafc;border-bottom:1px solid #dbe4ef;" +
        "display:flex;flex-direction:column;gap:10px;"
    );

    const personaRow = el("div", "display:flex;flex-wrap:wrap;gap:8px;align-items:center;");
    const personaLabel = el(
      "span",
      "font-size:12.5px;font-weight:700;color:#475569;margin-right:4px;",
      "Persona:"
    );
    personaRow.append(personaLabel);

    const personaButtons = {};
    for (const key of ["3602", "3101"]) {
      const p = PERSONAS[key];
      const btn = el("button", "", p.title);
      btn.type = "button";
      btn.dataset.persona = key;
      personaButtons[key] = btn;
      personaRow.append(btn);
    }

    const actionRow = el("div", "display:flex;flex-wrap:wrap;gap:8px;align-items:center;");
    const callBtn = el("button", "", "🎙️ Spustit hlasový hovor");
    callBtn.type = "button";

    const muteBtn = el("button", "", "🔇 Ztlumit mikrofon");
    muteBtn.type = "button";
    muteBtn.disabled = true;

    const camBtn = el("button", "", "📷 Kamera rozváděče (Proactive Video)");
    camBtn.type = "button";
    camBtn.setAttribute("aria-pressed", "false");

    actionRow.append(callBtn, muteBtn, camBtn);
    controls.append(personaRow, actionRow);

    // Stavový proužek (stav, latence, indikátor RMS, režim)
    const statusStrip = el(
      "div",
      "padding:9px 18px;background:#ffffff;border-bottom:1px solid #e2e8f0;" +
        "display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;font-size:13px;"
    );
    const statusLeft = el("div", "display:flex;align-items:center;gap:8px;flex-wrap:wrap;");
    const statusDot = el(
      "span",
      "width:10px;height:10px;border-radius:999px;display:inline-block;background:#94a3b8;"
    );
    const statusText = el("strong", "color:#0f172a;font-size:13px;", "Odpojeno");
    const modeBadge = el(
      "span",
      "font-size:11.5px;font-weight:600;padding:2px 8px;border-radius:999px;background:#e2e8f0;color:#334155;",
      "Připraveno"
    );
    statusLeft.append(statusDot, statusText, modeBadge);

    const statusRight = el("div", "display:flex;align-items:center;gap:12px;");
    const rmsWrap = el(
      "div",
      "display:flex;align-items:center;gap:6px;font-size:12px;color:#475569;"
    );
    const rmsTrack = el(
      "div",
      "width:68px;height:8px;border-radius:999px;background:#e2e8f0;overflow:hidden;"
    );
    const rmsFill = el(
      "div",
      "height:100%;width:0%;background:#0f766e;transition:width 60ms linear;"
    );
    rmsTrack.append(rmsFill);
    rmsWrap.append(el("span", "", "Hlas:"), rmsTrack);

    const latencyBadge = el(
      "span",
      "font-size:12px;font-weight:600;color:#475569;font-variant-numeric:tabular-nums;",
      "Latence: — ms"
    );
    statusRight.append(rmsWrap, latencyBadge);
    statusStrip.append(statusLeft, statusRight);

    // Živý náhled kamery rozváděče (zobrazen pouze když je kamera aktivní)
    const videoPanel = el(
      "div",
      "display:none;padding:10px 18px;background:#f0f6ff;border-bottom:1px solid #bfdbfe;" +
        "align-items:center;gap:12px;flex-wrap:wrap;"
    );
    const videoEl = el(
      "video",
      "width:160px;height:120px;object-fit:cover;border-radius:10px;background:#0f172a;border:1px solid #93c5fd;"
    );
    videoEl.autoplay = true;
    videoEl.muted = true;
    videoEl.playsInline = true;

    const canvasEl = document.createElement("canvas");
    canvasEl.hidden = true;

    const videoMeta = el("div", "font-size:12.5px;color:#1e3a8a;");
    const videoMetaTitle = el("div", "font-weight:700;", "Proactive Video aktivní (1 FPS JPEG 0.65)");
    const videoMetaInfo = el("div", "color:#475569;margin-top:2px;", "Inicializuji kameru…");
    videoMeta.append(videoMetaTitle, videoMetaInfo);
    videoPanel.append(videoEl, canvasEl, videoMeta);

    // Tělo dialogu: přepis + karty výsledků nástrojů
    const body = el(
      "div",
      "flex:1;min-height:220px;overflow-y:auto;padding:14px 18px;background:#f4f7fb;" +
        "display:grid;grid-template-columns:1fr;gap:14px;"
    );

    const transcriptSection = el(
      "div",
      "background:#ffffff;border:1px solid #dbe4ef;border-radius:12px;padding:12px 14px;"
    );
    const transcriptHeader = el(
      "div",
      "display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;"
    );
    transcriptHeader.append(
      el("div", "font-size:13px;font-weight:700;color:#1e3a8a;", "Živý obousměrný přepis")
    );
    const clearTxBtn = el(
      "button",
      "border:0;background:transparent;color:#64748b;font-size:12px;cursor:pointer;padding:2px 6px;",
      "Vymazat přepis"
    );
    clearTxBtn.type = "button";
    transcriptHeader.append(clearTxBtn);

    const transcriptList = el(
      "div",
      "display:flex;flex-direction:column;gap:8px;max-height:240px;overflow-y:auto;"
    );
    const txEmptyHint = el(
      "div",
      "font-size:13px;color:#64748b;",
      "Spusťte hovor nebo napište rychlý příkaz níže. Přepis obou stran se zobrazí v reálném čase."
    );
    transcriptList.append(txEmptyHint);
    transcriptSection.append(transcriptHeader, transcriptList);

    const toolsSection = el(
      "div",
      "background:#ffffff;border:1px solid #dbe4ef;border-radius:12px;padding:12px 14px;"
    );
    toolsSection.append(
      el(
        "div",
        "font-size:13px;font-weight:700;color:#1e3a8a;margin-bottom:8px;",
        "Nástroje a výsledky (polarita-agent-brana -> Decisions)"
      )
    );
    const toolsList = el(
      "div",
      "display:flex;flex-direction:column;gap:8px;max-height:220px;overflow-y:auto;"
    );
    const toolsEmptyHint = el(
      "div",
      "font-size:13px;color:#64748b;",
      "Zatím nebyl vyvolán žádný firemní nástroj."
    );
    toolsList.append(toolsEmptyHint);
    toolsSection.append(toolsList);

    body.append(transcriptSection, toolsSection);

    // Spodní vstup: Rychlý příkaz / test bez mikrofonu
    const footer = el(
      "form",
      "padding:12px 18px;background:#ffffff;border-top:1px solid #dbe4ef;" +
        "display:flex;flex-wrap:wrap;gap:8px;align-items:center;"
    );
    const textInput = el(
      "input",
      "flex:1 1 260px;padding:9px 12px;border:1px solid #cbd5e1;border-radius:9px;" +
        "font-size:13.5px;color:#0f172a;background:#ffffff;min-width:0;"
    );
    textInput.type = "text";
    textInput.maxLength = 600;
    textInput.placeholder =
      "Rychlý příkaz / test bez mikrofonu (např. Stav revizí nebo /tool spisy.search_ids {\"query\":\"POL-2026\"})";
    textInput.setAttribute("aria-label", "Rychlý příkaz nebo test bez mikrofonu");

    const sendTextBtn = el(
      "button",
      "padding:9px 14px;border-radius:9px;border:0;background:#0b5fff;color:#ffffff;" +
        "font-weight:600;font-size:13px;cursor:pointer;",
      "Odeslat příkaz"
    );
    sendTextBtn.type = "submit";

    const testToolBtn = el(
      "button",
      "padding:9px 12px;border-radius:9px;border:1px solid #cbd5e1;background:#f8fafc;color:#0f172a;" +
        "font-weight:600;font-size:13px;cursor:pointer;",
      "Test /tool"
    );
    testToolBtn.type = "button";

    footer.append(textInput, sendTextBtn, testToolBtn);

    dialog.append(header, controls, statusStrip, videoPanel, body, footer);
    overlay.append(dialog);
    if (!cfg.existingOverlay) {
      document.body.append(overlay);
    }

    // --- Pomocné funkce pro vykreslení UI ---

    function refreshControlsUI() {
      for (const key of Object.keys(personaButtons)) {
        const btn = personaButtons[key];
        const selected = state.persona === key;
        btn.disabled = state.active;
        btn.style.cssText =
          "padding:7px 12px;border-radius:999px;font-size:13px;font-weight:600;cursor:" +
          (state.active ? "not-allowed;" : "pointer;") +
          (selected
            ? "border:1px solid #0b5fff;background:#e0ecff;color:#0b46b5;"
            : "border:1px solid #cbd5e1;background:#ffffff;color:#334155;") +
          (state.active && !selected ? "opacity:0.55;" : "");
      }

      if (state.active) {
        callBtn.textContent = "⏹ Ukončit hovor";
        callBtn.style.cssText =
          "padding:9px 15px;border-radius:9px;border:0;background:#b91c1c;color:#ffffff;" +
          "font-weight:700;font-size:13.5px;cursor:pointer;";
      } else {
        callBtn.textContent = "🎙️ Spustit hlasový hovor";
        callBtn.style.cssText =
          "padding:9px 15px;border-radius:9px;border:0;background:#0b5fff;color:#ffffff;" +
          "font-weight:700;font-size:13.5px;cursor:pointer;";
      }

      muteBtn.disabled = !state.active || !state.micAvailable;
      muteBtn.textContent = state.micMuted ? "🔊 Zapnout mikrofon" : "🔇 Ztlumit mikrofon";
      muteBtn.style.cssText =
        "padding:9px 12px;border-radius:9px;border:1px solid #cbd5e1;font-weight:600;font-size:13px;" +
        (muteBtn.disabled
          ? "background:#f1f5f9;color:#94a3b8;cursor:not-allowed;"
          : state.micMuted
            ? "background:#fef3c7;color:#92400e;border-color:#fcd34d;cursor:pointer;"
            : "background:#ffffff;color:#0f172a;cursor:pointer;");

      camBtn.setAttribute("aria-pressed", state.cameraActive ? "true" : "false");
      camBtn.textContent = state.cameraActive
        ? "📷 Vypnout kameru (Proactive Video)"
        : "📷 Kamera rozváděče (Proactive Video)";
      camBtn.style.cssText =
        "padding:9px 12px;border-radius:9px;font-weight:600;font-size:13px;cursor:pointer;" +
        (state.cameraActive
          ? "border:1px solid #0f766e;background:#ecfdf5;color:#065f46;"
          : "border:1px solid #cbd5e1;background:#ffffff;color:#0f172a;");
    }

    function setStatus(kind, detailText) {
      state.status = kind;
      const meta = {
        idle: { dot: "#94a3b8", text: "Odpojeno" },
        connecting: { dot: "#d97706", text: "Připravuji relaci…" },
        connected: { dot: "#0b5fff", text: "Připojeno" },
        listening: { dot: "#0f766e", text: "Poslouchám" },
        speaking: { dot: "#2563eb", text: "Mluvím" },
        interrupted: { dot: "#b45309", text: "Přerušeno (barge-in)" },
        error: { dot: "#b91c1c", text: "Chyba spojení" },
      }[kind] || { dot: "#94a3b8", text: kind };

      statusDot.style.background = meta.dot;
      statusText.textContent = detailText ? `${meta.text} — ${detailText}` : meta.text;
    }

    function updateLatency(ms) {
      if (typeof ms === "number" && Number.isFinite(ms)) {
        state.lastTurnLatencyMs = Math.max(0, Math.round(ms));
        latencyBadge.textContent = `Latence: ${state.lastTurnLatencyMs} ms`;
      }
    }

    function updateRmsMeter(rms) {
      const pct = Math.min(100, Math.round((rms || 0) * 420));
      rmsFill.style.width = `${pct}%`;
      rmsFill.style.background = pct > 75 ? "#b45309" : "#0f766e";
    }

    function ensureTxNotEmpty() {
      if (txEmptyHint.parentNode === transcriptList) {
        txEmptyHint.remove();
      }
    }

    function appendTranscriptBubble(speakerKind, speakerLabel, initialText) {
      ensureTxNotEmpty();
      const isUser = speakerKind === "user";
      const isSys = speakerKind === "system";
      const wrap = el(
        "div",
        "padding:8px 11px;border-radius:10px;font-size:13.5px;line-height:1.45;" +
          (isSys
            ? "background:#f1f5f9;color:#475569;border:1px solid #e2e8f0;"
            : isUser
              ? "background:#eff6ff;color:#0f172a;border:1px solid #bfdbfe;align-self:flex-end;max-width:88%;"
              : "background:#f8fafc;color:#0f172a;border:1px solid #dbe4ef;align-self:flex-start;max-width:88%;")
      );
      const who = el(
        "div",
        "font-size:11px;font-weight:700;margin-bottom:2px;color:" +
          (isSys ? "#64748b" : isUser ? "#1e3a8a" : "#0f766e") +
          ";",
        speakerLabel
      );
      const bodyNode = el("div", "white-space:pre-wrap;word-break:break-word;", initialText || "");
      wrap.append(who, bodyNode);
      transcriptList.append(wrap);
      transcriptList.scrollTop = transcriptList.scrollHeight;
      return { wrap, bodyNode };
    }

    function appendToTurnBubble(side, chunkText) {
      if (!chunkText) return;
      const personaInfo = PERSONAS[state.persona];
      if (side === "user") {
        if (!state.currentUserBubble) {
          state.currentUserBubble = appendTranscriptBubble("user", "Vy", chunkText);
        } else {
          state.currentUserBubble.bodyNode.textContent += chunkText;
          transcriptList.scrollTop = transcriptList.scrollHeight;
        }
      } else {
        if (!state.currentAssistantBubble) {
          state.currentAssistantBubble = appendTranscriptBubble(
            "assistant",
            `${personaInfo.id} ${personaInfo.name}`,
            chunkText
          );
        } else {
          state.currentAssistantBubble.bodyNode.textContent += chunkText;
          transcriptList.scrollTop = transcriptList.scrollHeight;
        }
      }
    }

    function finalizeAssistantTurn(interrupted) {
      if (interrupted && state.currentAssistantBubble) {
        state.currentAssistantBubble.bodyNode.textContent += " [přerušeno]";
      }
      state.currentAssistantBubble = null;
      state.currentAssistantHasOutputTx = false;
      state.currentUserBubble = null;
    }

    function createToolCard(toolName, args) {
      if (toolsEmptyHint.parentNode === toolsList) {
        toolsEmptyHint.remove();
      }
      const card = el(
        "div",
        "border:1px solid #dbe4ef;border-radius:10px;padding:10px 12px;background:#fbfdff;font-size:13px;"
      );
      const top = el(
        "div",
        "display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:6px;"
      );
      const nameEl = el("strong", "color:#0f172a;font-size:13px;", toolName);
      const badges = el("div", "display:flex;gap:6px;flex-wrap:wrap;align-items:center;");

      const statusPill = el(
        "span",
        "font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;background:#fef3c7;color:#92400e;",
        "Probíhá…"
      );
      badges.append(statusPill);

      if (args && Object.prototype.hasOwnProperty.call(args, "validate_only")) {
        const valPill = el(
          "span",
          "font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;" +
            (args.validate_only
              ? "background:#dcfce7;color:#166534;"
              : "background:#e0ecff;color:#0b46b5;"),
          `validate_only: ${String(Boolean(args.validate_only))}`
        );
        badges.append(valPill);
      }

      top.append(nameEl, badges);

      const argsLine = el(
        "div",
        "font-size:12px;color:#475569;margin-top:4px;word-break:break-word;",
        `Vstup: ${JSON.stringify(args || {})}`
      );
      const resultContainer = el("div", "margin-top:8px;");
      card.append(top, argsLine, resultContainer);
      toolsList.prepend(card);
      return { card, badges, statusPill, resultContainer };
    }

    function updateToolCard(cardRef, ok, payload) {
      cardRef.statusPill.textContent = ok ? "OK" : "Chyba";
      cardRef.statusPill.style.cssText =
        "font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;" +
        (ok ? "background:#dcfce7;color:#166534;" : "background:#fef2f2;color:#b91c1c;");

      cardRef.resultContainer.replaceChildren();

      if (payload && typeof payload === "object") {
        if (
          Object.prototype.hasOwnProperty.call(payload, "validate_only") &&
          !cardRef.badges.querySelector("[data-validate-badge]")
        ) {
          const valBadge = el(
            "span",
            "font-size:11px;font-weight:700;padding:2px 8px;border-radius:999px;" +
              (payload.validate_only
                ? "background:#dcfce7;color:#166534;"
                : "background:#e0ecff;color:#0b46b5;"),
            payload.validate_only
              ? "validate_only: true (bez zápisu)"
              : "validate_only: false"
          );
          valBadge.dataset.validateBadge = "1";
          cardRef.badges.append(valBadge);
        }

        const decisionsHref =
          payload.decisions_url ||
          payload.approval_url ||
          payload.url ||
          ((payload.submitted_to_decisions || payload.approval_id) && cfg.decisionsUrl
            ? cfg.decisionsUrl
            : "");

        if (payload.submitted_to_decisions || payload.approval_id || decisionsHref) {
          const decRow = el(
            "div",
            "display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:7px 10px;" +
              "border-radius:8px;background:#fffbeb;border:1px solid #fde68a;margin-bottom:6px;"
          );
          const decText = el(
            "span",
            "font-size:12.5px;font-weight:600;color:#92400e;",
            payload.approval_id
              ? `Fronta Decisions · návrh ${payload.approval_id} (${payload.status || "pending"})`
              : "Odesláno ke schválení do Decisions"
          );
          decRow.append(decText);
          if (isSafeHref(decisionsHref)) {
            const link = el(
              "a",
              "font-size:12px;font-weight:700;padding:4px 10px;border-radius:7px;" +
                "background:#0b5fff;color:#ffffff;text-decoration:none;",
              "Otevřít v Decisions"
            );
            link.href = decisionsHref.trim();
            if (/^https?:\/\//i.test(decisionsHref.trim())) {
              link.target = "_blank";
              link.rel = "noopener";
            }
            decRow.append(link);
          }
          cardRef.resultContainer.append(decRow);
        }

        const listItems =
          payload.revize ||
          payload.spisy ||
          payload.deadlines ||
          payload.vysledky ||
          payload.items ||
          payload.records ||
          payload.tasks;

        if (Array.isArray(listItems) && listItems.length > 0) {
          const ul = el(
            "div",
            "display:flex;flex-direction:column;gap:5px;margin-bottom:6px;"
          );
          for (const item of listItems.slice(0, 8)) {
            if (!item || typeof item !== "object") continue;
            const row = el(
              "div",
              "display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px;" +
                "padding:6px 8px;border:1px solid #e2e8f0;border-radius:7px;background:#ffffff;"
            );
            const title =
              item.case_id ||
              item.spis ||
              item.nazev ||
              item.title ||
              item.predmet ||
              item.id ||
              "Záznam";
            const metaParts = [
              item.nazev && item.case_id ? item.nazev : null,
              item.klient || item.svj || item.objekt,
              item.stav || item.status,
              item.termin || item.platnost_do || item.due_date,
            ].filter(Boolean);

            const left = el("div", "min-width:0;");
            left.append(el("div", "font-weight:600;color:#0f172a;font-size:12.5px;", title));
            if (metaParts.length) {
              left.append(
                el("div", "font-size:12px;color:#475569;", metaParts.join(" · "))
              );
            }
            row.append(left);
            if (isSafeHref(item.url)) {
              const itemLink = el(
                "a",
                "font-size:12px;font-weight:600;color:#0b5fff;text-decoration:none;align-self:center;",
                "Detail"
              );
              itemLink.href = item.url.trim();
              if (/^https?:\/\//i.test(item.url.trim())) {
                itemLink.target = "_blank";
                itemLink.rel = "noopener";
              }
              row.append(itemLink);
            }
            ul.append(row);
          }
          cardRef.resultContainer.append(ul);
        }
      }

      const rawSummary = el(
        "pre",
        "margin:0;padding:8px 10px;border-radius:8px;background:#0f172a;color:#e2e8f0;" +
          "font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:11.5px;" +
          "max-height:120px;overflow:auto;white-space:pre-wrap;word-break:break-word;",
        typeof payload === "string" ? payload : JSON.stringify(payload, null, 2)
      );
      cardRef.resultContainer.append(rawSummary);
    }

    // --- Barge-in (< 10 ms) ---

    function triggerBargeIn(reasonLabel) {
      if (state.speakerNode) {
        state.speakerNode.port.postMessage({ type: "clear" });
      }
      state.speakerPlaying = false;
      setStatus("interrupted", reasonLabel || "uživatel vstoupil do řeči");
    }

    // --- Kamera rozváděče (Proactive Video) ---

    function sendVideoFrame() {
      if (!state.cameraActive || !state.ws || state.ws.readyState !== WebSocket.OPEN) return;
      if (videoEl.readyState < 2 || !videoEl.videoWidth || !videoEl.videoHeight) return;

      const scale = Math.min(1, VIDEO_MAX_WIDTH / videoEl.videoWidth);
      const w = Math.max(1, Math.round(videoEl.videoWidth * scale));
      const h = Math.max(1, Math.round(videoEl.videoHeight * scale));
      canvasEl.width = w;
      canvasEl.height = h;
      const ctx = canvasEl.getContext("2d");
      if (!ctx) return;
      ctx.drawImage(videoEl, 0, 0, w, h);

      const dataUrl = canvasEl.toDataURL("image/jpeg", VIDEO_JPEG_QUALITY);
      const commaIdx = dataUrl.indexOf(",");
      if (commaIdx === -1) return;
      const base64Jpeg = dataUrl.slice(commaIdx + 1);

      state.ws.send(
        JSON.stringify({
          realtimeInput: {
            mediaChunks: [
              {
                mimeType: "image/jpeg",
                data: base64Jpeg,
              },
            ],
          },
        })
      );
      state.cameraFrames += 1;
      videoMetaInfo.textContent = `${w}×${h} px · odesláno snímků: ${state.cameraFrames}`;
    }

    async function startCamera() {
      if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        appendTranscriptBubble(
          "system",
          "Kamera",
          "Prohlížeč nepodporuje přístup ke kameře (vyžadováno HTTPS)."
        );
        return;
      }
      try {
        const stream = await navigator.mediaDevices.getUserMedia({
          video: {
            facingMode: { ideal: "environment" },
            width: { ideal: VIDEO_MAX_WIDTH },
          },
          audio: false,
        });
        state.videoStream = stream;
        state.cameraActive = true;
        state.cameraFrames = 0;
        videoEl.srcObject = stream;
        videoPanel.style.display = "flex";
        videoMetaInfo.textContent = state.active
          ? "Odesílám 1 FPS JPEG (0.65)…"
          : "Náhled připraven — po spuštění hovoru začne odesílání 1 FPS JPEG.";
        if (state.videoTimer) clearInterval(state.videoTimer);
        state.videoTimer = setInterval(sendVideoFrame, VIDEO_INTERVAL_MS);
        refreshControlsUI();
      } catch (err) {
        state.cameraActive = false;
        appendTranscriptBubble(
          "system",
          "Kamera",
          `Nepodařilo se zapnout kameru: ${err.message || "přístup zamítnut"}`
        );
        refreshControlsUI();
      }
    }

    function stopCamera() {
      if (state.videoTimer) {
        clearInterval(state.videoTimer);
        state.videoTimer = null;
      }
      if (state.videoStream) {
        for (const track of state.videoStream.getTracks()) {
          track.stop();
        }
        state.videoStream = null;
      }
      videoEl.srcObject = null;
      videoPanel.style.display = "none";
      state.cameraActive = false;
      state.cameraFrames = 0;
      refreshControlsUI();
    }

    // --- Volání nástrojů výhradně přes serverovou bránu ---

    async function invokeServerTool(name, args) {
      const cardRef = createToolCard(name, args);
      const t0 = performance.now();
      let ok = false;
      let resultPayload;
      try {
        const resp = await fetch(`${cfg.apiBase}/tool`, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            persona: state.persona,
            name,
            args: args || {},
          }),
        });
        const text = await resp.text();
        let parsed;
        try {
          parsed = text ? JSON.parse(text) : {};
        } catch {
          parsed = { raw: text };
        }
        if (!resp.ok) {
          resultPayload = {
            error: parsed.error || parsed.detail || `HTTP ${resp.status}`,
            status: resp.status,
          };
        } else {
          ok = true;
          resultPayload = parsed;
        }
      } catch (err) {
        resultPayload = { error: err.message || "Chyba sítě při volání /api/hlas/tool" };
      }
      updateLatency(performance.now() - t0);
      updateToolCard(cardRef, ok, resultPayload);
      return resultPayload;
    }

    async function handleToolCalls(functionCalls) {
      if (!Array.isArray(functionCalls) || functionCalls.length === 0) return;
      const responses = [];
      for (const fc of functionCalls) {
        const toolName = fc.name || "neznamy_nastroj";
        const toolArgs = fc.args && typeof fc.args === "object" ? fc.args : {};
        const result = await invokeServerTool(toolName, toolArgs);
        responses.push({
          id: fc.id,
          name: toolName,
          response: boundToolPayload(toolName, result),
        });
      }
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.turnStartedAt = performance.now();
        state.ws.send(JSON.stringify({ toolResponse: { functionResponses: responses } }));
      }
    }

    // --- Zpracování zpráv Gemini Live WebSocket ---

    function handleLiveMessage(msg) {
      if (msg.setupComplete !== undefined) {
        if (state.turnStartedAt) updateLatency(performance.now() - state.turnStartedAt);
        setStatus(
          state.micAvailable ? "listening" : "connected",
          state.micAvailable ? "můžete mluvit" : "připraven textový vstup"
        );
        modeBadge.textContent = state.micAvailable
          ? "Mikrofon 16 kHz + Audio 24 kHz"
          : "Režim bez mikrofonu (text + Audio 24 kHz)";
        return;
      }

      if (msg.toolCall && Array.isArray(msg.toolCall.functionCalls)) {
        void handleToolCalls(msg.toolCall.functionCalls);
      }

      const sc = msg.serverContent;
      if (!sc) return;

      if (sc.interrupted) {
        triggerBargeIn("barge-in potvrzen serverem");
        finalizeAssistantTurn(true);
        return;
      }

      if (sc.inputTranscription && sc.inputTranscription.text) {
        state.turnStartedAt = performance.now();
        appendToTurnBubble("user", sc.inputTranscription.text);
      }

      if (sc.outputTranscription && sc.outputTranscription.text) {
        if (state.turnStartedAt) {
          updateLatency(performance.now() - state.turnStartedAt);
          state.turnStartedAt = 0;
        }
        state.currentAssistantHasOutputTx = true;
        appendToTurnBubble("assistant", sc.outputTranscription.text);
      }

      if (sc.modelTurn && Array.isArray(sc.modelTurn.parts)) {
        for (const part of sc.modelTurn.parts) {
          if (part.inlineData && part.inlineData.data) {
            const mime = String(part.inlineData.mimeType || "");
            if (mime.startsWith("audio/") && state.speakerNode) {
              if (state.turnStartedAt) {
                updateLatency(performance.now() - state.turnStartedAt);
                state.turnStartedAt = 0;
              }
              const pcmBuffer = base64ToArrayBuffer(part.inlineData.data);
              state.speakerNode.port.postMessage(
                { type: "audio", pcm16: pcmBuffer },
                [pcmBuffer]
              );
              if (!state.speakerPlaying) {
                state.speakerPlaying = true;
                setStatus("speaking", PERSONAS[state.persona].name);
              }
            }
          } else if (part.text && !part.thought && !state.currentAssistantHasOutputTx) {
            if (state.turnStartedAt) {
              updateLatency(performance.now() - state.turnStartedAt);
              state.turnStartedAt = 0;
            }
            appendToTurnBubble("assistant", part.text);
          }
        }
      }

      if (sc.turnComplete) {
        finalizeAssistantTurn(false);
        if (!state.speakerPlaying && state.active) {
          setStatus(
            state.micAvailable ? "listening" : "connected",
            state.micAvailable ? "můžete mluvit" : "připraven textový vstup"
          );
        }
      }
    }

    // --- Životní cyklus audio + WebSocket relace ---

    async function teardownSession(keepStatus) {
      state.active = false;
      state.speakerPlaying = false;
      state.micMuted = false;

      if (state.ws) {
        const wsToClose = state.ws;
        state.ws = null;
        try {
          if (wsToClose.readyState === WebSocket.OPEN) {
            wsToClose.send(JSON.stringify({ realtimeInput: { audioStreamEnd: true } }));
          }
          wsToClose.close(1000, "Hovor ukončen uživatelem");
        } catch {
          // Ignorovat chybu při zavírání
        }
      }

      if (state.speakerNode) {
        try {
          state.speakerNode.port.postMessage({ type: "clear" });
          state.speakerNode.disconnect();
        } catch {
          // Ignorovat
        }
        state.speakerNode = null;
      }

      if (state.micNode) {
        try {
          state.micNode.disconnect();
        } catch {
          // Ignorovat
        }
        state.micNode = null;
      }

      if (state.micSource) {
        try {
          state.micSource.disconnect();
        } catch {
          // Ignorovat
        }
        state.micSource = null;
      }

      if (state.silentSink) {
        try {
          state.silentSink.disconnect();
        } catch {
          // Ignorovat
        }
        state.silentSink = null;
      }

      if (state.micStream) {
        for (const track of state.micStream.getTracks()) {
          track.stop();
        }
        state.micStream = null;
      }
      state.micAvailable = false;

      if (state.audioCtx) {
        try {
          await state.audioCtx.close();
        } catch {
          // Ignorovat
        }
        state.audioCtx = null;
      }

      finalizeAssistantTurn(false);
      updateRmsMeter(0);
      modeBadge.textContent = "Připraveno";
      if (!keepStatus) setStatus("idle");
      refreshControlsUI();
    }

    async function initAudioPipeline(allowMic) {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) {
        throw new Error("Prohlížeč nepodporuje Web Audio API.");
      }
      const audioCtx = new AudioCtx();
      state.audioCtx = audioCtx;
      if (audioCtx.state === "suspended") {
        await audioCtx.resume();
      }
      await audioCtx.audioWorklet.addModule(cfg.workletUrl);

      const speakerNode = new AudioWorkletNode(audioCtx, "polarita-speaker-processor");
      speakerNode.connect(audioCtx.destination);
      speakerNode.port.onmessage = (event) => {
        const msg = event.data;
        if (!msg || typeof msg !== "object") return;
        if (msg.type === "playback_start") {
          state.speakerPlaying = true;
          if (state.active) setStatus("speaking", PERSONAS[state.persona].name);
        } else if (msg.type === "playback_end") {
          state.speakerPlaying = false;
          if (state.active) {
            setStatus(
              state.micAvailable ? "listening" : "connected",
              state.micAvailable ? "můžete mluvit" : "připraven textový vstup"
            );
          }
        }
      };
      state.speakerNode = speakerNode;

      if (!allowMic || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
        state.micAvailable = false;
        return;
      }

      try {
        const micStream = await navigator.mediaDevices.getUserMedia({
          audio: {
            channelCount: 1,
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
          },
          video: false,
        });
        state.micStream = micStream;
        state.micAvailable = true;

        const micSource = audioCtx.createMediaStreamSource(micStream);
        const micNode = new AudioWorkletNode(audioCtx, "polarita-mic-processor");
        const silentSink = audioCtx.createGain();
        silentSink.gain.value = 0;

        micNode.port.onmessage = (event) => {
          const msg = event.data;
          if (!msg || typeof msg !== "object") return;
          if (msg.type === "rms") {
            updateRmsMeter(msg.rms);
            return;
          }
          if (msg.type === "vad") {
            updateRmsMeter(msg.rms);
            if (state.speakerPlaying && !state.micMuted) {
              triggerBargeIn("lokální hlas přerušil výstup");
            }
            return;
          }
          if (msg.type === "audio" && msg.pcm16) {
            updateRmsMeter(msg.rms);
            if (state.ws && state.ws.readyState === WebSocket.OPEN && !state.micMuted) {
              state.turnStartedAt = state.turnStartedAt || performance.now();
              state.ws.send(
                JSON.stringify({
                  realtimeInput: {
                    audio: {
                      mimeType: "audio/pcm;rate=16000",
                      data: arrayBufferToBase64(msg.pcm16),
                    },
                  },
                })
              );
            }
          }
        };

        micSource.connect(micNode);
        micNode.connect(silentSink);
        silentSink.connect(audioCtx.destination);
        state.micSource = micSource;
        state.micNode = micNode;
        state.silentSink = silentSink;
      } catch (micErr) {
        state.micAvailable = false;
        appendTranscriptBubble(
          "system",
          "Mikrofon",
          `Mikrofon není dostupný (${micErr.message || "přístup zamítnut"}). Pokračuji v režimu textového vstupu + hlasové odpovědi.`
        );
      }
    }

    async function startSession(options = { allowMic: true }) {
      if (state.active) return;
      state.active = true;
      refreshControlsUI();
      setStatus("connecting", "žádám o jednorázový token…");
      const connectT0 = performance.now();

      try {
        await initAudioPipeline(Boolean(options.allowMic));

        const tokenResp = await fetch(`${cfg.apiBase}/token`, {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ persona: state.persona }),
        });
        if (!tokenResp.ok) {
          let errDetail = `HTTP ${tokenResp.status}`;
          try {
            const errJson = await tokenResp.json();
            if (errJson && (errJson.error || errJson.detail)) {
              errDetail = errJson.error || errJson.detail;
            }
          } catch {
            // Použij výchozí status
          }
          throw new Error(`Vydání ephemeral tokenu selhalo (${errDetail})`);
        }

        const tokenData = await tokenResp.json();
        const wsUrlBase = tokenData.ws_url;
        let token = tokenData.token;
        if (!wsUrlBase || !token) {
          throw new Error("Server nevrátil platný ws_url nebo jednorázový token.");
        }

        const sep = wsUrlBase.includes("?") ? "&" : "?";
        const ws = new WebSocket(`${wsUrlBase}${sep}access_token=${encodeURIComponent(token)}`);
        token = ""; // Okamžité uvolnění reference jednorázového tokenu
        state.ws = ws;

        await new Promise((resolve, reject) => {
          let settled = false;
          ws.addEventListener("open", () => {
            state.turnStartedAt = performance.now();
            if (tokenData.send_setup !== false) {
              const rawSetup =
                tokenData.setup && typeof tokenData.setup === "object"
                  ? tokenData.setup
                  : {
                      model: tokenData.model || "models/gemini-4-live",
                      generationConfig: {
                        responseModalities: ["AUDIO"],
                        speechConfig: {
                          voiceConfig: {
                            prebuiltVoiceConfig: {
                              voiceName:
                                tokenData.voice_name || PERSONAS[state.persona].voiceName,
                            },
                          },
                        },
                      },
                      ...(tokenData.system_instruction
                        ? {
                            systemInstruction: {
                              parts: [{ text: String(tokenData.system_instruction) }],
                            },
                          }
                        : {}),
                      ...(Array.isArray(tokenData.tools) ? { tools: tokenData.tools } : {}),
                      inputAudioTranscription: {},
                      outputAudioTranscription: {},
                    };
              ws.send(JSON.stringify({ setup: sanitizeZdrSetup(rawSetup) }));
            }
            updateLatency(performance.now() - connectT0);
            setStatus("connected", PERSONAS[state.persona].title);
            settled = true;
            resolve();
          });

          ws.addEventListener("message", async (event) => {
            let textData;
            if (typeof event.data === "string") {
              textData = event.data;
            } else if (event.data instanceof Blob) {
              textData = await event.data.text();
            } else {
              return;
            }
            let parsed;
            try {
              parsed = JSON.parse(textData);
            } catch {
              return;
            }
            handleLiveMessage(parsed);
          });

          ws.addEventListener("error", () => {
            if (!settled) {
              settled = true;
              reject(new Error("WebSocket spojení selhalo."));
            } else if (state.active) {
              setStatus("error", "chyba WebSocket přenosu");
            }
          });

          ws.addEventListener("close", (ev) => {
            if (!settled) {
              settled = true;
              reject(
                new Error(
                  `Relace uzavřena před připojením (kód ${ev.code}${ev.reason ? `: ${ev.reason}` : ""})`
                )
              );
              return;
            }
            if (state.ws === ws) {
              const reason = ev.reason ? ` (${ev.reason})` : "";
              void teardownSession(true);
              setStatus(ev.code === 1000 ? "idle" : "error", `ukončeno ${ev.code}${reason}`);
            }
          });
        });
      } catch (err) {
        appendTranscriptBubble("system", "Systém", err.message || "Nepodařilo se navázat hovor.");
        await teardownSession(true);
        setStatus("error", err.message || "nepodařilo se připojit");
      }
    }

    async function sendTextCommand(rawText) {
      const text = rawText.trim();
      if (!text) return;

      if (text.startsWith("/tool ")) {
        const parsed = parseDirectToolCommand(text);
        if (parsed) {
          textInput.value = "";
          await invokeServerTool(parsed.name, parsed.args);
        }
        return;
      }

      if (!state.active || !state.ws || state.ws.readyState !== WebSocket.OPEN) {
        await startSession({ allowMic: false });
      }
      if (!state.ws || state.ws.readyState !== WebSocket.OPEN) return;

      textInput.value = "";
      finalizeAssistantTurn(false);
      appendTranscriptBubble("user", "Vy (text)", text);
      state.turnStartedAt = performance.now();
      state.ws.send(
        JSON.stringify({
          clientContent: {
            turns: [{ role: "user", parts: [{ text }] }],
            turnComplete: true,
          },
        })
      );
    }

    // --- Události rozhraní ---

    function openModal() {
      overlay.hidden = false;
      overlay.style.display = "flex";
      refreshControlsUI();
      textInput.focus();
    }

    function closeModal() {
      if (state.cameraActive) stopCamera();
      if (state.active) void teardownSession(false);
      overlay.hidden = true;
      overlay.style.display = "none";
    }

    triggerBtn.addEventListener("click", openModal);
    closeBtn.addEventListener("click", closeModal);
    overlay.addEventListener("click", (ev) => {
      if (ev.target === overlay) closeModal();
    });

    document.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape" && !overlay.hidden) {
        ev.preventDefault();
        closeModal();
      }
    });

    for (const key of Object.keys(personaButtons)) {
      personaButtons[key].addEventListener("click", () => {
        if (state.active) return;
        state.persona = key;
        refreshControlsUI();
      });
    }

    callBtn.addEventListener("click", () => {
      if (state.active) {
        void teardownSession(false);
      } else {
        void startSession({ allowMic: true });
      }
    });

    muteBtn.addEventListener("click", () => {
      if (!state.active || !state.micNode) return;
      state.micMuted = !state.micMuted;
      state.micNode.port.postMessage({ type: "mute", muted: state.micMuted });
      refreshControlsUI();
    });

    camBtn.addEventListener("click", () => {
      if (state.cameraActive) stopCamera();
      else void startCamera();
    });

    clearTxBtn.addEventListener("click", () => {
      state.currentUserBubble = null;
      state.currentAssistantBubble = null;
      state.currentAssistantHasOutputTx = false;
      transcriptList.replaceChildren(txEmptyHint);
    });

    footer.addEventListener("submit", (ev) => {
      ev.preventDefault();
      void sendTextCommand(textInput.value);
    });

    testToolBtn.addEventListener("click", () => {
      const parsed = parseDirectToolCommand(textInput.value || "POL-2026-00010");
      if (parsed) {
        void invokeServerTool(parsed.name, parsed.args);
      }
    });

    window.addEventListener("beforeunload", () => {
      if (state.cameraActive) stopCamera();
      if (state.active) void teardownSession(true);
    });

    refreshControlsUI();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init, { once: true });
  } else {
    init();
  }
})();

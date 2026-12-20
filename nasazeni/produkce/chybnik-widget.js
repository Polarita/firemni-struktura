(function () {
  "use strict";
  if (window.PolaritaChybnik) return;

  var scriptEl = document.currentScript;
  var apiBase = (scriptEl && scriptEl.getAttribute("data-api-base")) || "/api/chyby";
  var appName = (scriptEl && scriptEl.getAttribute("data-app")) || "portal";
  var releaseTag = (scriptEl && scriptEl.getAttribute("data-release")) || "Polarita-5.7";

  var MAX_LOGS = 30;
  var MAX_SHOT_BYTES = 1572864;
  var consoleBuf = [];
  var networkBuf = [];
  var autoSentFingerprints = Object.create(null);
  var autoBurstTimestamps = [];
  var selectedSelector = "";
  var screenshotDataUrl = "";
  var picking = false;

  var SENSITIVE_QS = /^(token|access_token|refresh_token|id_token|code|state|password|heslo|passwd|pwd|secret|api_key|apikey|key|auth|authorization|session|session_token|sig|signature|cookie|email|tel|telefon|phone|rc|iban)$/i;

  function scrubText(val, maxLen) {
    var s = String(val == null ? "" : val);
    s = s.replace(/\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}\b/g, "[CENZUROVANO_JWT]");
    s = s.replace(/\b(Bearer|Basic)\s+[A-Za-z0-9._~+\/=-]{6,}/gi, "$1 [CENZUROVANO_TOKEN]");
    s = s.replace(/(__(?:Secure|Host)-[A-Za-z0-9._-]+|polzulip[a-z0-9_]*|pol_medusa_sid|MoodleSession[A-Za-z0-9_]*|i_like_gitea|_chatwoot_session)=[^;\s&"']+/gi, "$1=[CENZUROVANO]");
    s = s.replace(/(\b(?:password|heslo|passwd|pwd|secret|token|api[_-]?key|authorization|session|cookie)\b\s*[:=]\s*['"]?)([^'"\s,;}{]+)/gi, "$1[CENZUROVANO]");
    s = s.replace(/\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b/g, "[CENZUROVANO_EMAIL]");
    s = s.replace(/\b\d{6}\/\d{3,4}\b/g, "[CENZUROVANO_RC]");
    if (s.length > (maxLen || 500)) s = s.slice(0, maxLen || 500) + "…";
    return s;
  }

  function scrubUrl(rawUrl) {
    try {
      var u = new URL(String(rawUrl || location.href), location.href);
      u.username = "";
      u.password = "";
      u.hash = "";
      u.searchParams.forEach(function (v, k) {
        if (SENSITIVE_QS.test(k)) {
          u.searchParams.set(k, "[CENZUROVANO]");
        } else {
          u.searchParams.set(k, scrubText(v, 100));
        }
      });
      return scrubText(u.origin + u.pathname + (u.search || ""), 512);
    } catch (_) {
      return scrubText(rawUrl, 512);
    }
  }

  function pushRing(buf, entry) {
    buf.push(entry);
    if (buf.length > MAX_LOGS) buf.shift();
  }

  function formatArgs(args) {
    var parts = [];
    for (var i = 0; i < args.length; i++) {
      var a = args[i];
      if (a instanceof Error) {
        parts.push(a.name + ": " + a.message);
      } else if (typeof a === "object" && a !== null) {
        try { parts.push(JSON.stringify(a)); } catch (_) { parts.push("[objekt]"); }
      } else {
        parts.push(String(a));
      }
    }
    return scrubText(parts.join(" "), 500);
  }

  ["error", "warn"].forEach(function (lvl) {
    var orig = console[lvl];
    if (typeof orig !== "function") return;
    console[lvl] = function () {
      try {
        pushRing(consoleBuf, {
          ts: new Date().toISOString(),
          level: lvl,
          message: formatArgs(arguments)
        });
      } catch (_) {}
      return orig.apply(console, arguments);
    };
  });

  if (typeof window.fetch === "function") {
    var origFetch = window.fetch.bind(window);
    window.fetch = function (input, init) {
      var reqUrl = typeof input === "string" ? input : (input && input.url) || "";
      var method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
      var t0 = Date.now();
      return origFetch(input, init).then(
        function (resp) {
          if (resp && resp.status >= 400 && String(reqUrl).indexOf(apiBase) === -1) {
            pushRing(networkBuf, {
              ts: new Date().toISOString(),
              method: method,
              url: scrubUrl(reqUrl),
              status: resp.status,
              duration_ms: Date.now() - t0
            });
          }
          return resp;
        },
        function (err) {
          if (String(reqUrl).indexOf(apiBase) === -1) {
            pushRing(networkBuf, {
              ts: new Date().toISOString(),
              method: method,
              url: scrubUrl(reqUrl),
              status: 0,
              duration_ms: Date.now() - t0
            });
          }
          throw err;
        }
      );
    };
  }

  function sendAutoException(errorType, message, stack) {
    var key = errorType + "|" + String(message || "").slice(0, 120);
    if (autoSentFingerprints[key]) return;
    var now = Date.now();
    autoBurstTimestamps = autoBurstTimestamps.filter(function (t) { return now - t < 60000; });
    if (autoBurstTimestamps.length >= 5) return;
    autoBurstTimestamps.push(now);
    autoSentFingerprints[key] = true;

    try {
      fetch(apiBase + "/automaticky", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          title: scrubText("Automatická chyba: " + (errorType || "JS") + " — " + (message || ""), 160),
          severity: "stredni",
          app: appName,
          release: releaseTag,
          error_type: scrubText(errorType || "Error", 80),
          url: scrubUrl(location.href),
          message: scrubText(message, 800),
          stack_trace: scrubText(stack, 3000),
          console: consoleBuf.slice(-15),
          network: networkBuf.slice(-15)
        })
      }).catch(function () {});
    } catch (_) {}
  }

  window.addEventListener("error", function (ev) {
    if (!ev || (ev.filename && String(ev.filename).indexOf("chybnik-widget.js") !== -1)) return;
    var errObj = ev.error;
    sendAutoException(
      (errObj && errObj.name) || "WindowError",
      ev.message || (errObj && errObj.message) || "Neošetřená chyba skriptu",
      (errObj && errObj.stack) || ""
    );
  });

  window.addEventListener("unhandledrejection", function (ev) {
    var reason = ev && ev.reason;
    var msg = reason instanceof Error ? reason.message : scrubText(String(reason || "UnhandledRejection"), 400);
    if (msg.indexOf(apiBase) !== -1) return;
    sendAutoException(
      (reason && reason.name) || "UnhandledRejection",
      msg,
      (reason && reason.stack) || ""
    );
  });

  function describeElement(el) {
    if (!el || el.nodeType !== 1) return "";
    var parts = [];
    var cur = el;
    for (var depth = 0; cur && cur.nodeType === 1 && depth < 4; depth++) {
      var seg = cur.tagName.toLowerCase();
      if (cur.id && /^[A-Za-z0-9_-]{1,40}$/.test(cur.id)) {
        seg += "#" + cur.id;
        parts.unshift(seg);
        break;
      }
      if (cur.classList && cur.classList.length > 0) {
        var cls = Array.prototype.slice.call(cur.classList, 0, 2)
          .filter(function (c) { return /^[A-Za-z0-9_-]{1,32}$/.test(c); });
        if (cls.length) seg += "." + cls.join(".");
      }
      parts.unshift(seg);
      cur = cur.parentElement;
    }
    return parts.join(" > ").slice(0, 240);
  }

  function ensureUi() {
    if (document.getElementById("chybnik-launcher")) return;
    var btn = document.createElement("button");
    btn.id = "chybnik-launcher";
    btn.type = "button";
    btn.textContent = "Nahlásit chybu";
    btn.style.cssText = "position:fixed;bottom:16px;left:16px;z-index:9990;padding:8px 14px;border-radius:999px;border:1px solid #cbd5e1;background:#ffffff;color:#0f172a;font:600 13px/1.2 system-ui,sans-serif;box-shadow:0 4px 16px rgba(15,23,42,.15);cursor:pointer";
    btn.addEventListener("click", openModal);
    document.body.appendChild(btn);

    var modal = document.createElement("div");
    modal.id = "chybnik-modal";
    modal.hidden = true;
    modal.style.cssText = "position:fixed;inset:0;z-index:9998;background:rgba(15,23,42,.55);display:none;align-items:center;justify-content:center;padding:16px";
    modal.innerHTML =
      '<div style="width:min(680px,96vw);max-height:92vh;overflow:auto;background:#fff;border-radius:12px;border:1px solid #cbd5e1;box-shadow:0 24px 60px rgba(0,0,0,.3);padding:18px 20px;font:14px/1.45 system-ui,sans-serif;color:#0f172a">' +
      '  <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:12px">' +
      '    <strong style="font-size:17px">Nahlásit chybu nebo podnět</strong>' +
      '    <button id="chybnik-close" type="button" aria-label="Zavřít" style="border:0;background:transparent;font-size:20px;cursor:pointer;color:#64748b">✕</button>' +
      '  </div>' +
      '  <div style="display:grid;gap:10px">' +
      '    <label style="font-weight:600">Stručný název chyby *<br><input id="chybnik-title" type="text" maxlength="180" placeholder="Co nefunguje (např. tlačítko neodesílá formulář)" style="width:100%;box-sizing:border-box;padding:8px;border:1px solid #cbd5e1;border-radius:6px;margin-top:4px"></label>' +
      '    <label style="font-weight:600">Závažnost<br><select id="chybnik-sev" style="width:100%;padding:8px;border:1px solid #cbd5e1;border-radius:6px;margin-top:4px"><option value="nizka">Nízká (kosmetická vada)</option><option value="stredni" selected>Střední (omezuje práci)</option><option value="vysoka">Vysoká (nelze dokončit úkon)</option><option value="kriticka">Kritická (výpadek služby)</option></select></label>' +
      '    <label style="font-weight:600">Popis kroků k zopakování<br><textarea id="chybnik-desc" rows="3" maxlength="4000" placeholder="Co jste udělal před chybou a co se stalo místo očekávaného výsledku…" style="width:100%;box-sizing:border-box;padding:8px;border:1px solid #cbd5e1;border-radius:6px;margin-top:4px"></textarea></label>' +
      '    <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">' +
      '      <button id="chybnik-pick" type="button" style="padding:7px 12px;border-radius:6px;border:1px solid #cbd5e1;background:#f8fafc;cursor:pointer">Vybrat prvek na stránce</button>' +
      '      <button id="chybnik-shot" type="button" style="padding:7px 12px;border-radius:6px;border:1px solid #cbd5e1;background:#f8fafc;cursor:pointer">Pořídit snímek obrazovky</button>' +
      '      <label style="padding:7px 12px;border-radius:6px;border:1px solid #cbd5e1;background:#f8fafc;cursor:pointer;font-size:13px">Vložit obrázek ze souboru<input id="chybnik-file" type="file" accept="image/png,image/jpeg,image/webp" style="display:none"></label>' +
      '    </div>' +
      '    <div id="chybnik-shot-box" hidden style="border:1px solid #e2e8f0;border-radius:8px;padding:8px;background:#f8fafc">' +
      '      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px"><span style="font-size:12px;color:#475569">Náhled snímku (max 1,5 MiB)</span><button id="chybnik-shot-clear" type="button" style="border:0;background:transparent;color:#dc2626;cursor:pointer;font-size:12px">Odebrat snímek</button></div>' +
      '      <img id="chybnik-shot-img" alt="Náhled snímku" style="max-width:100%;max-height:200px;border-radius:6px;border:1px solid #cbd5e1">' +
      '    </div>' +
      '    <fieldset style="border:1px solid #e2e8f0;border-radius:8px;padding:10px 12px">' +
      '      <legend style="font-weight:600;font-size:13px;padding:0 6px">Kontrola přiložených dat před odesláním</legend>' +
      '      <label style="display:block;font-size:13px"><input id="chybnik-inc-sel" type="checkbox" checked> Vybraný prvek stránky: <code id="chybnik-sel-text">—</code></label>' +
      '      <label style="display:block;font-size:13px;margin-top:4px"><input id="chybnik-inc-shot" type="checkbox" checked> Přiložený snímek obrazovky</label>' +
      '      <label style="display:block;font-size:13px;margin-top:4px"><input id="chybnik-inc-con" type="checkbox" checked> Očištěné chyby konzole (<span id="chybnik-con-cnt">0</span>)</label>' +
      '      <label style="display:block;font-size:13px;margin-top:4px"><input id="chybnik-inc-net" type="checkbox" checked> Očištěné síťové chyby (<span id="chybnik-net-cnt">0</span>)</label>' +
      '      <details style="margin-top:8px"><summary style="cursor:pointer;font-size:12px;color:#1d4ed8">Zobrazit přesný náhled dat k odeslání (bez tajemství a PII)</summary><pre id="chybnik-preview" style="max-height:180px;overflow:auto;background:#0f172a;color:#e2e8f0;padding:10px;border-radius:6px;font-size:11px;white-space:pre-wrap"></pre></details>' +
      '    </fieldset>' +
      '    <div id="chybnik-status" style="font-size:13px"></div>' +
      '    <div style="display:flex;justify-content:flex-end;gap:8px">' +
      '      <button id="chybnik-cancel" type="button" style="padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#fff;cursor:pointer">Zrušit</button>' +
      '      <button id="chybnik-send" type="button" style="padding:8px 16px;border-radius:8px;border:0;background:#1d4ed8;color:#fff;font-weight:600;cursor:pointer">Odeslat hlášení</button>' +
      '    </div>' +
      '  </div>' +
      '</div>';
    document.body.appendChild(modal);

    document.getElementById("chybnik-close").addEventListener("click", closeModal);
    document.getElementById("chybnik-cancel").addEventListener("click", closeModal);
    document.getElementById("chybnik-pick").addEventListener("click", startPick);
    document.getElementById("chybnik-shot").addEventListener("click", captureScreen);
    document.getElementById("chybnik-file").addEventListener("change", onFilePicked);
    document.getElementById("chybnik-shot-clear").addEventListener("click", clearShot);
    document.getElementById("chybnik-send").addEventListener("click", submitReport);
    ["chybnik-title", "chybnik-sev", "chybnik-desc", "chybnik-inc-sel", "chybnik-inc-shot", "chybnik-inc-con", "chybnik-inc-net"].forEach(function (id) {
      document.getElementById(id).addEventListener("input", refreshPreview);
      document.getElementById(id).addEventListener("change", refreshPreview);
    });
    modal.addEventListener("paste", onPasteImage);
  }

  function buildPayload(forPreview) {
    var incSel = document.getElementById("chybnik-inc-sel").checked;
    var incShot = document.getElementById("chybnik-inc-shot").checked;
    var incCon = document.getElementById("chybnik-inc-con").checked;
    var incNet = document.getElementById("chybnik-inc-net").checked;
    var shotOut = "";
    if (incShot && screenshotDataUrl) {
      shotOut = forPreview ? "[PNG/JPEG/WebP snímek: " + Math.round((screenshotDataUrl.length * 3) / 4096) + " KiB]" : screenshotDataUrl;
    }
    return {
      title: document.getElementById("chybnik-title").value.trim(),
      severity: document.getElementById("chybnik-sev").value,
      description: document.getElementById("chybnik-desc").value.trim(),
      app: appName,
      release: releaseTag,
      url: scrubUrl(location.href),
      selector: incSel ? selectedSelector : "",
      console: incCon ? consoleBuf.slice() : [],
      network: incNet ? networkBuf.slice() : [],
      screenshot: shotOut,
      include: { selector: incSel, screenshot: incShot, console: incCon, network: incNet }
    };
  }

  function refreshPreview() {
    var selEl = document.getElementById("chybnik-sel-text");
    if (selEl) selEl.textContent = selectedSelector || "—";
    var cEl = document.getElementById("chybnik-con-cnt");
    if (cEl) cEl.textContent = String(consoleBuf.length);
    var nEl = document.getElementById("chybnik-net-cnt");
    if (nEl) nEl.textContent = String(networkBuf.length);
    var prev = document.getElementById("chybnik-preview");
    if (prev) prev.textContent = JSON.stringify(buildPayload(true), null, 2);
  }

  function openModal() {
    ensureUi();
    var m = document.getElementById("chybnik-modal");
    m.hidden = false;
    m.style.display = "flex";
    refreshPreview();
  }

  function closeModal() {
    var m = document.getElementById("chybnik-modal");
    if (!m) return;
    m.hidden = true;
    m.style.display = "none";
  }

  function startPick() {
    if (picking) return;
    picking = true;
    closeModal();
    var lastEl = null;
    var oldOutline = "";
    function onMove(ev) {
      if (lastEl) lastEl.style.outline = oldOutline;
      lastEl = ev.target;
      if (lastEl) {
        oldOutline = lastEl.style.outline;
        lastEl.style.outline = "2px solid #dc2626";
      }
    }
    function onClick(ev) {
      ev.preventDefault();
      ev.stopPropagation();
      cleanup();
      selectedSelector = describeElement(ev.target);
      openModal();
    }
    function onKey(ev) {
      if (ev.key === "Escape") {
        cleanup();
        openModal();
      }
    }
    function cleanup() {
      picking = false;
      if (lastEl) lastEl.style.outline = oldOutline;
      document.removeEventListener("mousemove", onMove, true);
      document.removeEventListener("click", onClick, true);
      document.removeEventListener("keydown", onKey, true);
    }
    document.addEventListener("mousemove", onMove, true);
    document.addEventListener("click", onClick, true);
    document.addEventListener("keydown", onKey, true);
  }

  function setScreenshot(dataUrl) {
    if (!dataUrl || dataUrl.length > Math.floor((MAX_SHOT_BYTES * 4) / 3) + 64) {
      document.getElementById("chybnik-status").textContent = "Snímek přesahuje povolený limit 1,5 MiB.";
      return;
    }
    screenshotDataUrl = dataUrl;
    var box = document.getElementById("chybnik-shot-box");
    var img = document.getElementById("chybnik-shot-img");
    img.src = dataUrl;
    box.hidden = false;
    refreshPreview();
  }

  function clearShot() {
    screenshotDataUrl = "";
    var box = document.getElementById("chybnik-shot-box");
    var img = document.getElementById("chybnik-shot-img");
    if (img) img.removeAttribute("src");
    if (box) box.hidden = true;
    refreshPreview();
  }

  function loadImageBlob(blob) {
    if (!blob || blob.size > MAX_SHOT_BYTES) {
      document.getElementById("chybnik-status").textContent = "Obrázek je příliš velký (max 1,5 MiB).";
      return;
    }
    var rd = new FileReader();
    rd.onload = function () { setScreenshot(String(rd.result || "")); };
    rd.readAsDataURL(blob);
  }

  function onFilePicked(ev) {
    var f = ev.target && ev.target.files && ev.target.files[0];
    if (f) loadImageBlob(f);
  }

  function onPasteImage(ev) {
    var items = (ev.clipboardData && ev.clipboardData.items) || [];
    for (var i = 0; i < items.length; i++) {
      if (items[i].type && items[i].type.indexOf("image/") === 0) {
        loadImageBlob(items[i].getAsFile());
        break;
      }
    }
  }

  function captureScreen() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getDisplayMedia) {
      document.getElementById("chybnik-status").textContent = "Prohlížeč nepodporuje přímý snímek — použijte Ctrl+V nebo výběr souboru.";
      return;
    }
    closeModal();
    navigator.mediaDevices.getDisplayMedia({ video: { preferCurrentTab: true }, audio: false })
      .then(function (stream) {
        var video = document.createElement("video");
        video.srcObject = stream;
        video.onloadedmetadata = function () {
          video.play().then(function () {
            var c = document.createElement("canvas");
            var w = Math.min(video.videoWidth || 1280, 1600);
            var h = Math.round((video.videoHeight || 720) * (w / (video.videoWidth || 1280)));
            c.width = w;
            c.height = h;
            c.getContext("2d").drawImage(video, 0, 0, w, h);
            stream.getTracks().forEach(function (t) { t.stop(); });
            var png = c.toDataURL("image/png");
            openModal();
            if (png.length > (MAX_SHOT_BYTES * 4) / 3) {
              png = c.toDataURL("image/jpeg", 0.82);
            }
            setScreenshot(png);
          });
        };
      })
      .catch(function () {
        openModal();
        document.getElementById("chybnik-status").textContent = "Pořízení snímku bylo zrušeno.";
      });
  }

  function submitReport() {
    var statusEl = document.getElementById("chybnik-status");
    var body = buildPayload(false);
    if (!body.title || body.title.length < 3) {
      statusEl.style.color = "#b91c1c";
      statusEl.textContent = "Vyplňte prosím stručný název chyby (alespoň 3 znaky).";
      return;
    }
    var sendBtn = document.getElementById("chybnik-send");
    sendBtn.disabled = true;
    statusEl.style.color = "#334155";
    statusEl.textContent = "Odesílám očištěné hlášení…";

    fetch(apiBase + "/hlaseni", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    })
      .then(function (r) { return r.json().then(function (d) { return { status: r.status, data: d }; }); })
      .then(function (res) {
        sendBtn.disabled = false;
        if (!res.data || !res.data.ok) {
          statusEl.style.color = "#b91c1c";
          statusEl.textContent = (res.data && res.data.error) || ("Chyba odeslání (HTTP " + res.status + ").");
          return;
        }
        statusEl.style.color = "#166534";
        var d = res.data;
        statusEl.textContent = (d.deduplicated
          ? "Aktualizován existující úkol #" + d.issue_id + " (výskyt č. " + d.occurrences + ", otisk " + d.fingerprint + ")."
          : "Založeno hlášení #" + d.issue_id + " (otisk " + d.fingerprint + ")" + (d.gitea_issue_number ? " · Gitea #" + d.gitea_issue_number : "") + ".");
        document.getElementById("chybnik-title").value = "";
        document.getElementById("chybnik-desc").value = "";
        clearShot();
      })
      .catch(function () {
        sendBtn.disabled = false;
        statusEl.style.color = "#b91c1c";
        statusEl.textContent = "Nepodařilo se spojit se serverem hlášení chyb.";
      });
  }

  window.PolaritaChybnik = {
    open: openModal,
    close: closeModal,
    scrubText: scrubText,
    scrubUrl: scrubUrl
  };

  function wirePageButtons() {
    var pageBtn = document.getElementById("chybnik-open-btn");
    if (pageBtn && !pageBtn.dataset.chybnikWired) {
      pageBtn.dataset.chybnikWired = "1";
      pageBtn.addEventListener("click", openModal);
    }
  }

  function initWidget() {
    ensureUi();
    wirePageButtons();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initWidget);
  } else {
    initWidget();
  }
})();

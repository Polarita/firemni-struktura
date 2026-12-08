/* Globální příkazová paleta Cmd+K / Ctrl+K pro Kokpit Polarita (M-02) */
(() => {
  const overlay = document.getElementById("cmdk-overlay");
  const input = document.getElementById("cmdk-input");
  const list = document.getElementById("cmdk-results");
  const meta = document.getElementById("cmdk-meta");
  const trigger = document.getElementById("cmdk-open");
  const closeBtn = document.getElementById("cmdk-close");
  if (!overlay || !input || !list) return;
  overlay.style.display = "none";
  overlay.hidden = true;

  const tailnet = overlay.dataset.tailnet || "";
  const apiBase = overlay.dataset.apiBase || "/api/hledat";
  const DRUH_LABEL = {
    klient: "Klient / SVJ",
    objekt: "Objekt",
    spis: "Spis",
    faktura: "Faktura",
    lhuta: "Lhůta",
    vault: "Vault",
  };
  const DRUH_BG = {
    klient: "#e0f2fe;color:#075985",
    objekt: "#dcfce7;color:#166534",
    spis: "#dbeafe;color:#1e3a8a",
    faktura: "#fce7f3;color:#9d174d",
    lhuta: "#ffedd5;color:#9a3412",
    vault: "#ede9fe;color:#5b21b6",
  };

  let items = [];
  let activeIdx = -1;
  let seq = 0;
  let timer = null;

  function resolveUrl(raw) {
    if (!raw) return "#";
    if (raw.startsWith("/pamet/") && tailnet) {
      return `https://${tailnet}:8446${raw}`;
    }
    return raw;
  }

  function openPalette() {
    overlay.hidden = false;
    overlay.style.display = "flex";
    input.focus();
    input.select();
    if (!input.value.trim()) {
      list.innerHTML =
        '<div style="padding:14px 16px;color:#64748b;font-size:13.5px">Zadejte číslo spisu (<code>POL-2026-00010</code>), IČO (<code>14180324</code>), ulici, název SVJ, číslo faktury, lhůtu nebo dotaz do Vaultu…</div>';
      meta.textContent = "Hledání bez ohledu na háčky a čárky · ↑↓ výběr · Enter otevřít · Esc zavřít";
    }
  }

  function closePalette() {
    overlay.style.display = "none";
    overlay.hidden = true;
    activeIdx = -1;
  }

  if (closeBtn) {
    closeBtn.addEventListener("click", closePalette);
  }

  function renderItems() {
    list.replaceChildren();
    if (!items.length) {
      const empty = document.createElement("div");
      empty.style.cssText = "padding:14px 16px;color:#64748b;font-size:13.5px";
      empty.textContent = "Nic nenalezeno pro tento dotaz (nebo nemáte oprávnění kanceláře pro danou agendu).";
      list.append(empty);
      return;
    }
    items.forEach((item, idx) => {
      const a = document.createElement("a");
      const href = resolveUrl(item.url);
      a.href = href;
      if (href.startsWith("https://")) {
        a.target = "_blank";
        a.rel = "noopener";
      }
      a.dataset.idx = String(idx);
      a.style.cssText =
        "display:flex;justify-content:space-between;align-items:flex-start;gap:10px;padding:10px 14px;text-decoration:none;color:#0f172a;border-bottom:1px solid #eef2f6;" +
        (idx === activeIdx ? "background:#eff6ff;" : "background:#fff;");
      a.addEventListener("mouseenter", () => {
        activeIdx = idx;
        highlight();
      });

      const left = document.createElement("div");
      left.style.minWidth = "0";
      const title = document.createElement("div");
      title.style.cssText = "font-weight:600;font-size:14px;word-break:break-word";
      title.textContent = item.titulek || item.id;
      const sub = document.createElement("div");
      sub.style.cssText = "font-size:12.5px;color:#64748b;margin-top:2px;word-break:break-word";
      sub.textContent = item.podtitulek || "";
      left.append(title, sub);

      const badge = document.createElement("span");
      badge.style.cssText =
        "flex-shrink:0;font-size:11.5px;font-weight:700;padding:2px 8px;border-radius:999px;background:" +
        (DRUH_BG[item.druh] || "#e2e8f0;color:#334155");
      badge.textContent = DRUH_LABEL[item.druh] || item.druh;

      a.append(left, badge);
      list.append(a);
    });
  }

  function highlight() {
    for (const el of list.querySelectorAll("a[data-idx]")) {
      el.style.background = Number(el.dataset.idx) === activeIdx ? "#eff6ff" : "#fff";
    }
  }

  async function runSearch(q) {
    const cur = ++seq;
    const trimmed = q.trim();
    if (!trimmed) {
      items = [];
      activeIdx = -1;
      openPalette();
      return;
    }
    meta.textContent = "Vyhledávám…";
    const t0 = performance.now();
    try {
      const res = await fetch(`${apiBase}?q=${encodeURIComponent(trimmed)}`, {
        credentials: "same-origin",
      });
      if (cur !== seq) return;
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (cur !== seq) return;
      items = data.vysledky || [];
      activeIdx = items.length ? 0 : -1;
      const totalMs = Math.round(performance.now() - t0);
      meta.textContent = `Nalezeno ${data.celkem} výsledků · DB ${data.query_ms} ms / celkem ${totalMs} ms · PostgreSQL bezdiakritický index`;
      renderItems();
    } catch (err) {
      if (cur !== seq) return;
      meta.textContent = `Chyba vyhledávání: ${err.message}`;
    }
  }

  if (trigger) trigger.addEventListener("click", openPalette);
  overlay.addEventListener("click", (e) => {
    if (e.target === overlay) closePalette();
  });

  document.addEventListener("keydown", (e) => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
      e.preventDefault();
      if (overlay.hidden) openPalette();
      else closePalette();
      return;
    }
    if (overlay.hidden) return;
    if (e.key === "Escape") {
      e.preventDefault();
      closePalette();
    } else if (e.key === "ArrowDown" && items.length) {
      e.preventDefault();
      activeIdx = (activeIdx + 1) % items.length;
      highlight();
    } else if (e.key === "ArrowUp" && items.length) {
      e.preventDefault();
      activeIdx = (activeIdx - 1 + items.length) % items.length;
      highlight();
    } else if (e.key === "Enter" && activeIdx >= 0 && items[activeIdx]) {
      e.preventDefault();
      const href = resolveUrl(items[activeIdx].url);
      closePalette();
      if (href.startsWith("https://")) window.open(href, "_blank", "noopener");
      else location.href = href;
    }
  });

  input.addEventListener("input", () => {
    clearTimeout(timer);
    timer = setTimeout(() => runSearch(input.value), 80);
  });
})();

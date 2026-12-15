#!/usr/bin/env python3
"""Offline-first terénní PWA a synchronizační jádro pro revizní a montážní techniky (krok M-13).

Čistý Python 3.10+ (pouze standardní knihovna) + čisté HTML5/CSS/JS bez externích závislostí.
Vlastníci dle plánu Polarita-5.4: 3701 (Ondřej Němec), 3403 (Lukáš Král), 3801 (Šárka Benešová).

Funkce modulu:
1. Generuje kompletní PWA balíček (`manifest.webmanifest`, `sw.js` s cache-first + offline
   fallbackem a `IndexedDB` úložištěm `polarita_field_pwa_v1`, mobilní HTML aplikaci `/teren`
   s režimem „Letadlo / Offline“, kontrolním seznamem, fotoaparátem s GPS/časem, podpisem
   prstem na canvasu a offline diktátem hlasové poznámky).
2. Serverově vynucuje kontrolní seznam (checklist) dle typu výjezdu (`revize_ez`,
   `montaz_rozvadece`, `havarie_p1`) -> při nekompletnosti `HTTP 422 CHECKLIST_NEKOMPLETNI`.
3. Propojuje se s tvrdým kalibračním zámkem měřidel z M-08 -> při prošlé kalibraci nebo
   neaktivním měřidle tvrdě odmítne uzavření (`HTTP 422 KALIBRACE_PROPADLA`).
4. Ověřuje fotodokumentaci s GPS a časem (min. 5 fotek, SHA-256 každé fotky), podpis prstem
   (`signature_svg` / `signature_png_b64`) a offline diktát do fronty pro lokální `Parakeet`
   v zóně `sandbox_airgap` s tvrdým zámkem `Kanál R = FAIL_CLOSED`.
5. Idempotentní synchronizační fronta (`sync_offline_batch`) zaručuje 0 duplicit při
   opakovaném odeslání téhož `client_sync_id` / `idempotency_key` (`deduplicated: true`).
6. Generuje deterministický neměnný PDF v1.4 protokol (`%PDF-1.4`) se SHA-256 otiskem,
   zapisuje jej do `/spisy` a fronty `Paperless-ngx` ve stavu `LOCKED`.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
import unicodedata
from typing import Any
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

VERSION = "3.35"
RELEASE_TAG = "Polarita-5.4"
PRAGUE_TZ = ZoneInfo("Europe/Prague")

PWA_IDB_NAME = "polarita_field_pwa_v1"
PWA_CACHE_NAME = "polarita-teren-pwa-v1-3.35"
KANAL_R_MODE = "FAIL_CLOSED"
AIRGAP_ZONE = "sandbox_airgap"
STT_ENGINE = "parakeet"
KOKPIT_HLAS_ROUTE = "/kokpit-hlas"

MIN_PHOTOS_REQUIRED = 5
MAX_POST_BODY_BYTES = 10_485_760
SPIS_RE = re.compile(r"^POL-(?:[0-9]{4}-[0-9]{5}|[0-9]+)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,80}$")
UNSAFE_SVG_RE = re.compile(
    r"<\s*script\b|\bon\w+\s*=|javascript\s*:|<\s*foreignobject\b",
    re.IGNORECASE,
)

FORBIDDEN_KANAL_R_KEYS = frozenset(
    {
        "emotion_analysis",
        "sentiment_analysis",
        "stress_analysis",
        "tone_analysis",
        "voice_biometrics",
        "analyze_channel_r",
        "evaluate_channel_r",
        "channel_r_emotion",
    }
)

CHECKLIST_TEMPLATES: dict[str, tuple[dict[str, Any], ...]] = {
    "revize_ez": (
        {
            "id": "vizualni_prohlidka",
            "label": "Vizuální prohlídka rozváděčů, krytí a značení obvodů",
            "required": True,
        },
        {
            "id": "izolacni_odpor",
            "label": "Měření izolačního odporu obvodů a přívodů",
            "required": True,
        },
        {
            "id": "impedance_smycky",
            "label": "Měření impedance poruchové smyčky a jistících prvků",
            "required": True,
        },
        {
            "id": "proudove_chranice",
            "label": "Ověření funkce a vybavovacího času proudových chráničů",
            "required": True,
        },
        {
            "id": "pospojeni_uzemneni",
            "label": "Kontrola ochranného pospojení a uzemňovací soustavy",
            "required": True,
        },
        {
            "id": "poznamka_zavady",
            "label": "Poznámka k případným drobným závadám a doporučením",
            "required": False,
        },
    ),
    "montaz_rozvadece": (
        {
            "id": "kontrola_kusovniku",
            "label": "Kontrola osazení přístrojů a mechanického upevnění",
            "required": True,
        },
        {
            "id": "utahovaci_momenty",
            "label": "Kontrola dotažení silových i ovládacích svorek",
            "required": True,
        },
        {
            "id": "oznaceni_pristroju",
            "label": "Štítkování přístrojů, svorkovnic a vložení schématu zapojení",
            "required": True,
        },
        {
            "id": "zkouska_funkce",
            "label": "Funkční zkouška a ověření jištění před uvedením do provozu",
            "required": True,
        },
        {
            "id": "predani_klientovi",
            "label": "Poučení obsluhy a předání průvodní dokumentace",
            "required": True,
        },
        {
            "id": "poznamka_montaz",
            "label": "Doplňující montážní poznámka technika",
            "required": False,
        },
    ),
    "havarie_p1": (
        {
            "id": "odpojeni_nebezpeci",
            "label": "Bezpečné zajištění místa zásahu a odpojení vadné části",
            "required": True,
        },
        {
            "id": "diagnostika_poruchy",
            "label": "Identifikace příčiny poruchy nebo zkratu",
            "required": True,
        },
        {
            "id": "nouzova_oprava",
            "label": "Provedení trvalé opravy nebo bezpečného provizoria",
            "required": True,
        },
        {
            "id": "zkouska_pod_napetim",
            "label": "Kontrola izolačního stavu a bezpečnosti po obnovení napájení",
            "required": True,
        },
        {
            "id": "predani_objektu",
            "label": "Předání zajištěného objektu správci nebo pohotovosti",
            "required": True,
        },
        {
            "id": "poznamka_havarie",
            "label": "Poznámka k následnému servisnímu zásahu",
            "required": False,
        },
    ),
}

DISPATCH_TYPE_LABELS: dict[str, str] = {
    "revize_ez": "Pravidelná / výchozí revize elektroinstalace",
    "montaz_rozvadece": "Montáž a předání rozváděče",
    "havarie_p1": "Havarijní výjezd P1",
}


class FieldPwaError(Exception):
    """Deterministická chyba doménového jádra terénní PWA s HTTP kódem."""

    def __init__(
        self,
        status_code: int,
        error_code: str,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = int(status_code)
        self.error_code = str(error_code)
        self.message = str(message)
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status_code,
            "error_code": self.error_code,
            "message": self.message,
            "details": self.details,
        }


def _now_prague_iso() -> str:
    return datetime.now(PRAGUE_TZ).replace(microsecond=0).isoformat()


def _prague_today() -> date:
    return datetime.now(PRAGUE_TZ).date()


def _parse_iso_date(value: Any, field_name: str) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    if not isinstance(value, str) or not value.strip():
        raise FieldPwaError(
            422,
            "KALIBRACE_PROPADLA",
            f"Chybí platné datum kalibrace v poli {field_name}.",
            details={"field": field_name},
        )
    raw = value.strip()
    try:
        return date.fromisoformat(raw[:10])
    except ValueError:
        raise FieldPwaError(
            422,
            "KALIBRACE_PROPADLA",
            f"Neplatný formát data v poli {field_name}: {raw!r}.",
            details={"field": field_name, "value": raw},
        ) from None


def _parse_iso_timestamp(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FieldPwaError(
            422,
            "FOTODOKUMENTACE_NEKOMPLETNI",
            f"Chybí časová stopa ({field_name}).",
            details={"field": field_name},
        )
    raw = value.strip()
    normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        datetime.fromisoformat(normalized)
    except ValueError:
        raise FieldPwaError(
            422,
            "FOTODOKUMENTACE_NEKOMPLETNI",
            f"Neplatná časová stopa ({field_name}): {raw!r}.",
            details={"field": field_name, "value": raw},
        ) from None
    return raw


def _canonical_json_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _decode_b64_bytes(raw_b64: str, field_name: str, error_code: str) -> bytes:
    cleaned = raw_b64.strip()
    if cleaned.startswith("data:") and "," in cleaned:
        _, cleaned = cleaned.split(",", 1)
    if not cleaned:
        raise FieldPwaError(
            422,
            error_code,
            f"Prázdná binární data v poli {field_name}.",
            details={"field": field_name},
        )
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise FieldPwaError(
            422,
            error_code,
            f"Neplatné base64 kódování v poli {field_name}: {exc}",
            details={"field": field_name},
        ) from None
    if not decoded:
        raise FieldPwaError(
            422,
            error_code,
            f"Dekódovaný obsah pole {field_name} je prázdný.",
            details={"field": field_name},
        )
    return decoded


def _validate_safe_id(value: str, field_name: str, error_code: str = "NEPLATNY_IDENTIFIKATOR") -> str:
    cleaned = str(value or "").strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or not SAFE_ID_RE.fullmatch(cleaned)
    ):
        raise FieldPwaError(
            422,
            error_code,
            f"Neplatný identifikátor v poli {field_name}: povoleny jsou pouze znaky [A-Za-z0-9._-] bez '..' a lomítek.",
            details={"field": field_name, "value": cleaned[:80]},
        )
    return cleaned


def _ensure_within_base(base: Path, target: Path) -> Path:
    resolved_base = base.resolve()
    resolved_target = target.resolve()
    try:
        resolved_target.relative_to(resolved_base)
    except ValueError:
        raise FieldPwaError(
            422,
            "NEPLATNA_CESTA",
            f"Cílová cesta '{target.name}' opouští povolený základní adresář.",
            details={"target": target.name},
        ) from None
    return resolved_target


def _fsync_dir(directory: Path) -> None:
    """Provede `fsync` nad adresářem, aby bylo přejmenování souboru odolné vůči výpadku napájení."""
    try:
        dir_fd = os.open(str(directory), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError:
        pass
    finally:
        os.close(dir_fd)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(
        f".{path.name}.tmp.{os.getpid()}.{threading.get_ident()}.{secrets.token_hex(4)}"
    )
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        _fsync_dir(path.parent)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    _atomic_write_bytes(path, text.encode("utf-8"))


# --- Generátor PWA balíčku (manifest, Service Worker, mobilní HTML /teren) --------------------

def build_manifest() -> dict[str, Any]:
    """Vrátí definici `manifest.webmanifest` pro offline-first terénní PWA."""
    icon_svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 192 192">'
        '<rect width="192" height="192" rx="32" fill="#0f172a"/>'
        '<path d="M108 26L52 106h42l-10 60 56-80H98l10-60z" fill="#38bdf8"/>'
        "</svg>"
    )
    icon_data_uri = "data:image/svg+xml;base64," + base64.b64encode(icon_svg.encode("utf-8")).decode("ascii")
    return {
        "name": "Polarita Terén PWA",
        "short_name": "Polarita Terén",
        "description": "Offline-first terénní aplikace pro revizní a montážní techniky Polarita s.r.o.",
        "version": VERSION,
        "start_url": "/teren",
        "scope": "/teren",
        "display": "standalone",
        "orientation": "portrait",
        "background_color": "#0f172a",
        "theme_color": "#1e3a8a",
        "lang": "cs",
        "icons": [
            {
                "src": icon_data_uri,
                "sizes": "192x192",
                "type": "image/svg+xml",
                "purpose": "any maskable",
            },
            {
                "src": icon_data_uri,
                "sizes": "512x512",
                "type": "image/svg+xml",
                "purpose": "any",
            },
        ],
    }


def render_manifest_json() -> str:
    return json.dumps(build_manifest(), ensure_ascii=False, indent=2) + "\n"


def render_service_worker_js() -> str:
    """Vygeneruje čistý Service Worker `sw.js` s cache-first strategií, offline fallbackem a IndexedDB vazbou."""
    return f"""/* Polarita Teren PWA Service Worker ({RELEASE_TAG}) */
const CACHE_NAME = "{PWA_CACHE_NAME}";
const IDB_STORAGE_NAME = "{PWA_IDB_NAME}";
const OFFLINE_FALLBACK_URL = "/teren";
const CORE_SHELL_ASSETS = [
  "/teren",
  "/teren/offline",
  "/teren/manifest.webmanifest"
];

self.addEventListener("install", (event) => {{
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(CORE_SHELL_ASSETS)).then(() => self.skipWaiting())
  );
}});

self.addEventListener("activate", (event) => {{
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.filter((key) => key !== CACHE_NAME).map((oldKey) => caches.delete(oldKey))
      )
    ).then(() => self.clients.claim())
  );
}});

function offlineJsonResponse(reason) {{
  return new Response(
    JSON.stringify({{
      offline: true,
      queued_to_idb: IDB_STORAGE_NAME,
      reason: reason || "offline_mode",
      kanal_r: "{KANAL_R_MODE}"
    }}),
    {{
      status: 503,
      headers: {{ "Content-Type": "application/json; charset=utf-8" }}
    }}
  );
}}

self.addEventListener("fetch", (event) => {{
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) {{
    return;
  }}

  if (req.method === "POST" && url.pathname.startsWith("/api/teren/")) {{
    event.respondWith(
      fetch(req.clone()).catch(() => offlineJsonResponse("network_unavailable"))
    );
    return;
  }}

  if (req.method !== "GET") {{
    return;
  }}

  if (url.pathname.startsWith("/api/teren/")) {{
    event.respondWith(
      caches.open(CACHE_NAME).then(async (cache) => {{
        const cached = await cache.match(req);
        try {{
          const netRes = await fetch(req);
          if (netRes && netRes.ok && url.origin === self.location.origin) {{
          cache.put(req, netRes.clone());
        }}
          return netRes;
        }} catch (_err) {{
          if (cached) {{
            return cached;
          }}
          return offlineJsonResponse("api_cached_miss");
        }}
      }})
    );
    return;
  }}

  /* Cache-first pro aplikační shell /teren s offline fallbackem */
  event.respondWith(
    caches.match(req).then((cachedResponse) => {{
      if (cachedResponse) {{
        fetch(req).then((fresh) => {{
          if (fresh && fresh.ok && url.origin === self.location.origin) {{
            caches.open(CACHE_NAME).then((cache) => cache.put(req, fresh));
          }}
        }}).catch(() => {{}});
        return cachedResponse;
      }}
      return fetch(req).then((networkResponse) => {{
        if (networkResponse && networkResponse.ok && url.origin === self.location.origin) {{
          const clone = networkResponse.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, clone));
        }}
        return networkResponse;
      }}).catch(async () => {{
        const fallback = await caches.match(OFFLINE_FALLBACK_URL);
        if (fallback) {{
          return fallback;
        }}
        const offlinePage = await caches.match("/teren/offline");
        if (offlinePage) {{
          return offlinePage;
        }}
        return new Response(
          "<!doctype html><html lang='cs'><meta charset='utf-8'><body><h1>Offline režim Polarita Terén</h1><p>Data zůstávají uložena v IndexedDB (" + IDB_STORAGE_NAME + ").</p></body></html>",
          {{ status: 200, headers: {{ "Content-Type": "text/html; charset=utf-8" }} }}
        );
      }});
    }})
  );
}});

self.addEventListener("sync", (event) => {{
  if (event.tag === "polarita-teren-sync") {{
    event.waitUntil(
      self.clients.matchAll({{ includeUncontrolled: true }}).then((clients) => {{
        for (const client of clients) {{
          client.postMessage({{ type: "POLARITA_SYNC_TRIGGER", storage: IDB_STORAGE_NAME }});
        }}
      }})
    );
  }}
}});
"""


def render_offline_fallback_html() -> str:
    """Statická záložní stránka pro offline stav mimo cache hlavního shellu."""
    return f"""<!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polarita Terén — Offline režim</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 0; padding: 20px; }}
  .card {{ max-width: 560px; margin: 24px auto; background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 20px; }}
  .badge {{ display: inline-block; background: #f59e0b; color: #0f172a; font-weight: 700; padding: 4px 10px; border-radius: 999px; font-size: 12px; }}
  a.btn {{ display: inline-block; margin-top: 14px; background: #0284c7; color: #fff; text-decoration: none; padding: 10px 14px; border-radius: 8px; font-weight: 600; }}
</style>
</head>
<body>
  <div class="card">
    <span class="badge">LETADLO / OFFLINE FALLBACK</span>
    <h1>Polarita Terén PWA ({VERSION})</h1>
    <p>Zařízení je bez signálu (sklep / trafostanice). Veškeré rozpracované protokoly, fotky s GPS, podpis prstem i hlasové diktáty zůstávají bezpečně v lokálním úložišti <code>{PWA_IDB_NAME}</code>.</p>
    <a class="btn" href="/teren">Otevřít uloženou terénní aplikaci</a>
  </div>
</body>
</html>
"""


def render_mobile_html() -> str:
    """Vygeneruje mobilní HTML5/CSS/JS aplikaci `/teren` s IndexedDB, režimem Letadlo, checklistem, fotoaparátem, podpisem a diktátem."""
    templates_json = json.dumps(CHECKLIST_TEMPLATES, ensure_ascii=False)
    labels_json = json.dumps(DISPATCH_TYPE_LABELS, ensure_ascii=False)
    return f"""<!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<meta name="theme-color" content="#1e3a8a">
<link rel="manifest" href="/teren/manifest.webmanifest">
<title>Polarita Terén PWA ({RELEASE_TAG})</title>
<style>
  :root {{
    --bg: #0f172a;
    --panel: #1e293b;
    --border: #334155;
    --text: #f8fafc;
    --muted: #94a3b8;
    --accent: #0284c7;
    --ok: #16a34a;
    --warn: #d97706;
    --danger: #dc2626;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: system-ui, -apple-system, sans-serif;
    background: var(--bg);
    color: var(--text);
    padding: 12px;
    line-height: 1.4;
  }}
  .wrap {{ max-width: 720px; margin: 0 auto; }}
  header {{
    background: linear-gradient(135deg, #1e3a8a, #0f172a);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px;
    margin-bottom: 12px;
  }}
  .row {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap; }}
  h1 {{ font-size: 18px; margin: 0 0 4px; }}
  .sub {{ font-size: 12px; color: #cbd5e1; }}
  .pill {{
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 700;
  }}
  .pill-online {{ background: var(--ok); color: #fff; }}
  .pill-offline {{ background: var(--warn); color: #0f172a; }}
  .card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px;
    margin-bottom: 12px;
  }}
  .card h2 {{ font-size: 15px; margin: 0 0 10px; color: #38bdf8; }}
  label.item {{
    display: flex;
    flex-direction: column;
    gap: 6px;
    padding: 8px;
    border-radius: 8px;
    background: #0f172a;
    margin-bottom: 6px;
    border: 1px solid #1e293b;
  }}
  .item-head {{
    display: flex;
    align-items: flex-start;
    gap: 10px;
  }}
  .item-controls {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    padding-left: 24px;
  }}
  .item-defect-flag {{
    display: inline-flex;
    align-items: center;
    gap: 4px;
    font-size: 12px;
    color: #fca5a5;
  }}
  .draft-row {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    padding: 8px;
    border-radius: 8px;
    background: #0f172a;
    border: 1px solid var(--border);
    margin-bottom: 6px;
    font-size: 12px;
  }}
  input[type="text"], select, textarea {{
    width: 100%;
    padding: 9px 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: #0f172a;
    color: var(--text);
    margin-top: 4px;
  }}
  button {{
    border: none;
    border-radius: 8px;
    padding: 10px 14px;
    font-weight: 700;
    cursor: pointer;
    color: #fff;
    background: var(--accent);
  }}
  button.secondary {{ background: #475569; }}
  button.warn {{ background: var(--warn); color: #0f172a; }}
  button.ok {{ background: var(--ok); }}
  canvas#signature-pad {{
    width: 100%;
    height: 160px;
    background: #ffffff;
    border-radius: 8px;
    touch-action: none;
    border: 2px solid var(--border);
  }}
  .meta-box {{
    font-family: ui-monospace, monospace;
    font-size: 12px;
    background: #0f172a;
    padding: 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    overflow-x: auto;
  }}
  .photo-list {{ list-style: none; padding: 0; margin: 8px 0 0; font-size: 12px; }}
  .photo-list li {{ padding: 6px 8px; background: #0f172a; border-radius: 6px; margin-bottom: 4px; }}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="row">
      <div>
        <h1>Polarita Terén PWA</h1>
        <div class="sub">Polarita s.r.o. · Verze {VERSION} · Úložiště <code>{PWA_IDB_NAME}</code></div>
      </div>
      <span id="net-pill" class="pill pill-online">ONLINE</span>
    </div>
    <div class="row" style="margin-top: 10px;">
      <button id="btn-airplane" type="button" class="warn">Přepnout režim Letadlo / Offline</button>
      <button id="btn-download-day" type="button" class="secondary">Stáhnout ranní výjezdy</button>
    </div>
  </header>

  <section class="card" id="drafts-panel">
    <h2>0. Rozpracované koncepty podle spisu</h2>
    <div id="drafts-list" class="sub">Žádné uložené koncepty.</div>
  </section>

  <section class="card">
    <h2>1. Aktivní výjezd a kalibrační zámek (M-08)</h2>
    <div class="row">
      <div style="flex:1;min-width:180px;">
        <label>Číslo spisu
          <input id="spis-id" type="text" value="POL-2026-00413">
        </label>
      </div>
      <div style="flex:1;min-width:180px;">
        <label>Typ výjezdu
          <select id="dispatch-type">
            <option value="revize_ez">revize_ez — Revize elektroinstalace</option>
            <option value="montaz_rozvadece">montaz_rozvadece — Montáž rozváděče</option>
            <option value="havarie_p1">havarie_p1 — Havarijní zásah P1</option>
          </select>
        </label>
      </div>
    </div>
    <div class="row" style="margin-top:8px;">
      <div style="flex:1;min-width:180px;">
        <label>Evidenční číslo měřidla
          <input id="meter-id" type="text" value="MER-E2A-001">
        </label>
      </div>
      <div style="flex:1;min-width:180px;">
        <label>Platnost kalibrace do
          <input id="meter-valid-until" type="text" value="2027-06-30">
        </label>
      </div>
    </div>
  </section>

  <section class="card">
    <h2>2. Povinný kontrolní seznam (serverově vynucený)</h2>
    <div id="checklist-box"></div>
  </section>

  <section class="card">
    <h2>3. Fotodokumentace s GPS a časovou stopou (min. {MIN_PHOTOS_REQUIRED} fotek)</h2>
    <input id="photo-input" type="file" accept="image/*" capture="environment" multiple>
    <ul id="photo-list" class="photo-list"></ul>
  </section>

  <section class="card">
    <h2>4. Podpis prstem předání prací</h2>
    <label>Jméno přebírajícího / technika
      <input id="signer-name" type="text" value="Lukáš Král">
    </label>
    <div style="margin-top:8px;">
      <canvas id="signature-pad" width="640" height="160"></canvas>
    </div>
    <div class="row" style="margin-top:8px;">
      <button id="btn-clear-sig" type="button" class="secondary">Smazat podpis</button>
    </div>
  </section>

  <section class="card">
    <h2>5. Hlasová poznámka (offline Parakeet / online Kokpit hlas)</h2>
    <div class="sub">Zámek zpracování: <code>Kanál R = {KANAL_R_MODE}</code> · Zóna přepisu: <code>{AIRGAP_ZONE}</code></div>
    <div class="row" style="margin-top:8px;">
      <button id="btn-dictate" type="button" class="secondary">Nahrát offline hlasovou poznámku</button>
    </div>
    <textarea id="voice-note-text" rows="3" placeholder="Poznámka / lokální přepis po návratu na signál..."></textarea>
  </section>

  <section class="card">
    <h2>6. Fronta a idempotentní synchronizace</h2>
    <div class="row">
      <button id="btn-save-offline" type="button" class="secondary">Uložit / aktualizovat koncept</button>
      <button id="btn-sync-now" type="button" class="ok">Synchronizovat do /spisy a Paperless-ngx</button>
    </div>
    <div id="conflict-box" class="meta-box" style="display:none;margin-top:10px;border-color:#dc2626;color:#fecaca;">
      <div id="conflict-message"></div>
      <div class="row" style="margin-top:8px;">
        <button id="btn-create-amendment" type="button" class="warn">Založit opravný dodatek</button>
      </div>
    </div>
    <pre id="sync-status" class="meta-box" style="margin-top:10px;">Připraveno k práci v terénu.</pre>
  </section>
</div>

<script>
(() => {{
  const IDB_STORE_NAME = "{PWA_IDB_NAME}";
  const LAST_SPIS_KEY = "polarita_teren_last_spis";
  const CHECKLIST_MAP = {templates_json};
  const TYPE_LABELS = {labels_json};

  let airplaneMode = false;
  let activeTechnicianId = "";
  let capturedPhotos = [];
  let signatureStrokes = [];
  let currentStroke = [];
  let isDrawing = false;
  let queuedAudioChunks = [];
  let mediaRecorder = null;
  let activeDraftSyncId = null;
  let pendingAmendmentOf = "";
  let pendingAmendmentProtocolId = "";
  let conflictContext = null;

  function isOffline() {{
    return airplaneMode || !navigator.onLine;
  }}

  function refreshNetworkBadge() {{
    const pill = document.getElementById("net-pill");
    if (isOffline()) {{
      pill.textContent = "LETADLO / OFFLINE";
      pill.className = "pill pill-offline";
    }} else {{
      pill.textContent = "ONLINE";
      pill.className = "pill pill-online";
    }}
  }}

  function openFieldStorage() {{
    return new Promise((resolve, reject) => {{
      const req = indexedDB.open(IDB_STORE_NAME, 2);
      req.onupgradeneeded = (ev) => {{
        const storeRoot = ev.target.result;
        if (!storeRoot.objectStoreNames.contains("dispatches")) {{
          storeRoot.createObjectStore("dispatches", {{ keyPath: "spis_id" }});
        }}
        if (!storeRoot.objectStoreNames.contains("sync_queue")) {{
          storeRoot.createObjectStore("sync_queue", {{ keyPath: "client_sync_id" }});
        }}
        if (!storeRoot.objectStoreNames.contains("drafts")) {{
          storeRoot.createObjectStore("drafts", {{ keyPath: "spis_id" }});
        }}
      }};
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => reject(req.error);
    }});
  }}

  async function idbGet(storeName, key) {{
    const storeRoot = await openFieldStorage();
    return new Promise((resolve, reject) => {{
      const tx = storeRoot.transaction(storeName, "readonly");
      const req = tx.objectStore(storeName).get(key);
      req.onsuccess = () => resolve(req.result || null);
      req.onerror = () => reject(req.error);
    }});
  }}

  async function idbPut(storeName, value) {{
    const storeRoot = await openFieldStorage();
    return new Promise((resolve, reject) => {{
      const tx = storeRoot.transaction(storeName, "readwrite");
      tx.objectStore(storeName).put(value);
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => reject(tx.error);
    }});
  }}

  async function idbAll(storeName) {{
    const storeRoot = await openFieldStorage();
    return new Promise((resolve, reject) => {{
      const tx = storeRoot.transaction(storeName, "readonly");
      const req = tx.objectStore(storeName).getAll();
      req.onsuccess = () => resolve(req.result || []);
      req.onerror = () => reject(req.error);
    }});
  }}

  async function idbDelete(storeName, key) {{
    const storeRoot = await openFieldStorage();
    return new Promise((resolve, reject) => {{
      const tx = storeRoot.transaction(storeName, "readwrite");
      tx.objectStore(storeName).delete(key);
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => reject(tx.error);
    }});
  }}

  async function sha256Hex(buffer) {{
    const digest = await crypto.subtle.digest("SHA-256", buffer);
    return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
  }}

  function renderChecklist() {{
    const kind = document.getElementById("dispatch-type").value;
    const box = document.getElementById("checklist-box");
    const items = CHECKLIST_MAP[kind] || [];
    box.innerHTML = "";
    const info = document.createElement("div");
    info.className = "sub";
    info.style.marginBottom = "8px";
    info.textContent = TYPE_LABELS[kind] || kind;
    box.appendChild(info);

    for (const item of items) {{
      const label = document.createElement("label");
      label.className = "item";
      const head = document.createElement("div");
      head.className = "item-head";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.dataset.itemId = item.id;
      cb.addEventListener("change", () => {{ formDirty = true; }});
      const span = document.createElement("span");
      span.textContent = item.label + (item.required ? " *" : " (volitelné)");
      head.appendChild(cb);
      head.appendChild(span);
      label.appendChild(head);

      const controls = document.createElement("div");
      controls.className = "item-controls";
      const defectWrap = document.createElement("span");
      defectWrap.className = "item-defect-flag";
      const defectCb = document.createElement("input");
      defectCb.type = "checkbox";
      defectCb.dataset.defectId = item.id;
      defectCb.addEventListener("change", () => {{
        if (defectCb.checked) cb.checked = true;
        formDirty = true;
      }});
      const defectText = document.createElement("span");
      defectText.textContent = "Závada";
      defectWrap.appendChild(defectCb);
      defectWrap.appendChild(defectText);
      controls.appendChild(defectWrap);

      const noteInput = document.createElement("input");
      noteInput.type = "text";
      noteInput.dataset.noteId = item.id;
      noteInput.placeholder = item.id === "poznamka_zavady"
        ? "Popište zjištěnou závadu (propíše se do PDF)..."
        : "Poznámka / popis závady (volitelné)...";
      noteInput.addEventListener("input", () => {{
        if (noteInput.value.trim()) {{
          cb.checked = true;
          if (item.id === "poznamka_zavady") defectCb.checked = true;
        }}
        formDirty = true;
      }});
      controls.appendChild(noteInput);
      label.appendChild(controls);
      box.appendChild(label);
    }}
  }}

  function readChecklistAnswers() {{
    const answers = {{}};
    for (const cb of document.querySelectorAll("#checklist-box input[data-item-id]")) {{
      const itemId = cb.dataset.itemId;
      const defectCb = document.querySelector(`#checklist-box input[data-defect-id="${{itemId}}"]`);
      const noteInput = document.querySelector(`#checklist-box input[data-note-id="${{itemId}}"]`);
      const note = noteInput ? noteInput.value.trim() : "";
      const isDefect = Boolean((defectCb && defectCb.checked) || (itemId === "poznamka_zavady" && note));
      if (isDefect || note) {{
        answers[itemId] = {{
          checked: Boolean(cb.checked || isDefect || note),
          defect: isDefect,
          result: isDefect ? "ZAVADA" : "OK",
          note: note,
          defect_note: isDefect ? note : ""
        }};
      }} else {{
        answers[itemId] = Boolean(cb.checked);
      }}
    }}
    return answers;
  }}

  function applyChecklistAnswers(answers) {{
    const map = answers && typeof answers === "object" ? answers : {{}};
    for (const cb of document.querySelectorAll("#checklist-box input[data-item-id]")) {{
      const itemId = cb.dataset.itemId;
      const defectCb = document.querySelector(`#checklist-box input[data-defect-id="${{itemId}}"]`);
      const noteInput = document.querySelector(`#checklist-box input[data-note-id="${{itemId}}"]`);
      const val = map[itemId];
      if (val && typeof val === "object") {{
        cb.checked = Boolean(val.checked || val.ok || val.defect || val.note || val.defect_note);
        if (defectCb) defectCb.checked = Boolean(val.defect || val.has_defect || val.result === "ZAVADA");
        if (noteInput) noteInput.value = String(val.defect_note || val.note || "");
      }} else if (typeof val === "string") {{
        cb.checked = Boolean(val.trim());
        if (defectCb) defectCb.checked = Boolean(val.trim() && itemId === "poznamka_zavady");
        if (noteInput) noteInput.value = val;
      }} else {{
        cb.checked = Boolean(val);
        if (defectCb) defectCb.checked = false;
        if (noteInput) noteInput.value = "";
      }}
    }}
  }}

  async function currentGpsCoords() {{
    if (!navigator.geolocation) {{
      return {{ lat: 50.0755, lon: 14.4378, accuracy_m: 15.0 }};
    }}
    return new Promise((resolve) => {{
      navigator.geolocation.getCurrentPosition(
        (pos) => resolve({{
          lat: Number(pos.coords.latitude.toFixed(6)),
          lon: Number(pos.coords.longitude.toFixed(6)),
          accuracy_m: Number((pos.coords.accuracy || 10).toFixed(1))
        }}),
        () => resolve({{ lat: 50.0755, lon: 14.4378, accuracy_m: 25.0 }}),
        {{ enableHighAccuracy: true, timeout: 4000 }}
      );
    }});
  }}

  function renderPhotos() {{
    const ul = document.getElementById("photo-list");
    ul.innerHTML = "";
    capturedPhotos.forEach((p, idx) => {{
      const li = document.createElement("li");
      li.textContent = `#${{idx + 1}} ${{p.filename}} | GPS ${{p.gps.lat}},${{p.gps.lon}} | ${{p.captured_at}} | sha256:${{p.sha256.slice(0, 12)}}...`;
      ul.appendChild(li);
    }});
  }}

  const canvas = document.getElementById("signature-pad");
  const ctx = canvas.getContext("2d");
  ctx.lineWidth = 2.5;
  ctx.lineCap = "round";
  ctx.strokeStyle = "#0f172a";

  function canvasPoint(ev) {{
    const rect = canvas.getBoundingClientRect();
    return {{
      x: Number((((ev.clientX - rect.left) / rect.width) * canvas.width).toFixed(1)),
      y: Number((((ev.clientY - rect.top) / rect.height) * canvas.height).toFixed(1))
    }};
  }}

  canvas.addEventListener("pointerdown", (ev) => {{
    isDrawing = true;
    const pt = canvasPoint(ev);
    currentStroke = [pt];
    ctx.beginPath();
    ctx.moveTo(pt.x, pt.y);
  }});

  canvas.addEventListener("pointermove", (ev) => {{
    if (!isDrawing) return;
    const pt = canvasPoint(ev);
    currentStroke.push(pt);
    ctx.lineTo(pt.x, pt.y);
    ctx.stroke();
  }});

  function endStroke() {{
    if (!isDrawing) return;
    isDrawing = false;
    if (currentStroke.length > 0) {{
      signatureStrokes.push(currentStroke);
    }}
    currentStroke = [];
  }}
  canvas.addEventListener("pointerup", endStroke);
  canvas.addEventListener("pointercancel", endStroke);

  function buildSignaturePayload() {{
    const paths = signatureStrokes.map((st) => {{
      const cmds = st.map((p, i) => `${{i === 0 ? "M" : "L"}}${{p.x}} ${{p.y}}`).join(" ");
      return `<path d="${{cmds}}" fill="none" stroke="#0f172a" stroke-width="2.5"/>`;
    }}).join("");
    const svg = paths ? `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${{canvas.width}} ${{canvas.height}}">${{paths}}</svg>` : "";
    const dataUrl = canvas.toDataURL("image/png");
    const pngB64 = dataUrl.includes(",") ? dataUrl.split(",", 2)[1] : "";
    return {{
      signer_name: document.getElementById("signer-name").value.trim(),
      signed_at: new Date().toISOString(),
      signature_svg: svg,
      signature_png_b64: signatureStrokes.length ? pngB64 : "",
      strokes: signatureStrokes
    }};
  }}

  function redrawSignatureCanvas() {{
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    for (const st of signatureStrokes) {{
      if (!Array.isArray(st) || st.length === 0) continue;
      ctx.beginPath();
      ctx.moveTo(st[0].x, st[0].y);
      for (let i = 1; i < st.length; i++) {{
        ctx.lineTo(st[i].x, st[i].y);
      }}
      ctx.stroke();
    }}
  }}

  function buildSyncPayload(opts) {{
    const options = opts || {{}};
    const spisId = document.getElementById("spis-id").value.trim();
    const stablePrefix = `draft-${{spisId}}`;
    let clientSyncId = options.explicitSyncId || "";
    if (!clientSyncId) {{
      if (!options.forceNewSyncId && activeDraftSyncId && activeDraftSyncId.startsWith(stablePrefix)) {{
        clientSyncId = activeDraftSyncId;
      }} else {{
        clientSyncId = `${{stablePrefix}}-${{Date.now()}}`;
      }}
    }}
    activeDraftSyncId = clientSyncId;
    const payload = {{
      client_sync_id: clientSyncId,
      idempotency_key: clientSyncId,
      spis_id: spisId,
      dispatch_type: document.getElementById("dispatch-type").value,
      technician_id: activeTechnicianId || "",
      updated_at: new Date().toISOString(),
      meter: {{
        evidencni_cislo: document.getElementById("meter-id").value.trim(),
        kalibrace_platna_do: document.getElementById("meter-valid-until").value.trim(),
        stav: "aktivni"
      }},
      checklist: readChecklistAnswers(),
      photos: capturedPhotos,
      signature: buildSignaturePayload(),
      voice_dictations: [
        {{
          dictation_id: `dict-${{spisId}}`,
          mode: isOffline() ? "offline_parakeet_queue" : "online_kokpit_hlas",
          target_engine: "{STT_ENGINE}",
          target_zone: "{AIRGAP_ZONE}",
          kanal_r: "{KANAL_R_MODE}",
          text_preview: document.getElementById("voice-note-text").value.trim(),
          audio_b64: queuedAudioChunks[0] || ""
        }}
      ]
    }};
    if (pendingAmendmentOf) {{
      payload.amendment_of_protocol_id = pendingAmendmentOf;
      if (pendingAmendmentProtocolId) {{
        payload.protocol_id = pendingAmendmentProtocolId;
      }}
    }}
    return payload;
  }}

  document.getElementById("btn-airplane").addEventListener("click", () => {{
    airplaneMode = !airplaneMode;
    refreshNetworkBadge();
  }});

  document.getElementById("dispatch-type").addEventListener("change", renderChecklist);

  document.getElementById("photo-input").addEventListener("change", async (ev) => {{
    const files = Array.from(ev.target.files || []);
    const gps = await currentGpsCoords();
    for (const file of files) {{
      const buf = await file.arrayBuffer();
      const sha = await sha256Hex(buf);
      const bytes = new Uint8Array(buf);
      let bin = "";
      for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
      capturedPhotos.push({{
        filename: file.name,
        captured_at: new Date().toISOString(),
        gps,
        sha256: sha,
        content_b64: btoa(bin)
      }});
    }}
    renderPhotos();
  }});

  document.getElementById("btn-clear-sig").addEventListener("click", () => {{
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    signatureStrokes = [];
  }});

  document.getElementById("btn-dictate").addEventListener("click", async () => {{
    const status = document.getElementById("sync-status");
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
      status.textContent = "Mikrofon není v tomto prohlížeči dostupný — použijte textový přepis poznámky.";
      return;
    }}
    if (mediaRecorder && mediaRecorder.state === "recording") {{
      mediaRecorder.stop();
      document.getElementById("btn-dictate").textContent = "Nahrát offline hlasovou poznámku";
      return;
    }}
    const stream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
    const chunks = [];
    mediaRecorder = new MediaRecorder(stream);
    mediaRecorder.ondataavailable = (e) => chunks.push(e.data);
    mediaRecorder.onstop = async () => {{
      stream.getTracks().forEach(t => t.stop());
      const blob = new Blob(chunks, {{ type: "audio/webm" }});
      const buf = await blob.arrayBuffer();
      const bytes = new Uint8Array(buf);
      let bin = "";
      for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
      queuedAudioChunks.push(btoa(bin));
      status.textContent = `Offline diktát uložen do fronty pro Parakeet ({AIRGAP_ZONE}, Kanál R = {KANAL_R_MODE}).`;
    }};
    mediaRecorder.start();
    document.getElementById("btn-dictate").textContent = "Zastavit nahrávání diktátu";
  }});

  document.getElementById("btn-download-day").addEventListener("click", async () => {{
    const status = document.getElementById("sync-status");
    if (isOffline()) {{
      const cached = await idbAll("dispatches");
      status.textContent = JSON.stringify({{
        offline: true,
        cached_count: cached.length,
        dispatches: cached
      }}, null, 2);
      return;
    }}
    const res = await fetch("/api/teren/vyjezdy", {{ credentials: "same-origin" }});
    const data = await res.json();
    if (data && data.technician_id) {{
      activeTechnicianId = String(data.technician_id);
    }}
    const dispatches = Array.isArray(data && data.dispatches) ? data.dispatches : [];
    const storeRoot = await openFieldStorage();
    await new Promise((resolve, reject) => {{
      const tx = storeRoot.transaction("dispatches", "readwrite");
      const store = tx.objectStore("dispatches");
      store.clear();
      for (const d of dispatches) {{
        store.put(d);
      }}
      tx.oncomplete = () => resolve(true);
      tx.onerror = () => reject(tx.error);
    }});
    status.textContent = JSON.stringify(data, null, 2);
  }});

  let formDirty = false;
  let lastSavedSyncId = null;
  for (const elId of ["spis-id", "dispatch-type", "meter-id", "meter-valid-until", "signer-name", "voice-note-text"]) {{
    const el = document.getElementById(elId);
    if (el) {{
      el.addEventListener("input", () => {{ formDirty = true; }});
      el.addEventListener("change", () => {{ formDirty = true; }});
    }}
  }}

  async function saveOrUpdateDraftOffline() {{
    const spisId = document.getElementById("spis-id").value.trim();
    const existingDraft = spisId ? await idbGet("drafts", spisId) : null;
    const queued = await idbAll("sync_queue");
    const existingQueuedForSpis = queued.filter((q) => q.spis_id === spisId);
    const reuseSyncId = (existingDraft && existingDraft.client_sync_id)
      || (existingQueuedForSpis.length > 0 ? existingQueuedForSpis[0].client_sync_id : "");
    const payload = buildSyncPayload({{ explicitSyncId: reuseSyncId || undefined }});
    for (const stale of existingQueuedForSpis) {{
      if (stale.client_sync_id && stale.client_sync_id !== payload.client_sync_id) {{
        await idbDelete("sync_queue", stale.client_sync_id);
      }}
    }}
    await idbPut("sync_queue", payload);
    if (spisId) {{
      await idbPut("drafts", payload);
      try {{ localStorage.setItem(LAST_SPIS_KEY, spisId); }} catch (_e) {{}}
    }}
    formDirty = false;
    lastSavedSyncId = payload.client_sync_id;
    activeDraftSyncId = payload.client_sync_id;
    await renderDraftsList();
    return {{ payload, updated: Boolean(existingDraft || existingQueuedForSpis.length > 0) }};
  }}

  function applyDraftToForm(draft) {{
    if (!draft || typeof draft !== "object") return;
    if (draft.spis_id) document.getElementById("spis-id").value = draft.spis_id;
    if (draft.dispatch_type) document.getElementById("dispatch-type").value = draft.dispatch_type;
    renderChecklist();
    if (draft.meter) {{
      if (draft.meter.evidencni_cislo) document.getElementById("meter-id").value = draft.meter.evidencni_cislo;
      if (draft.meter.kalibrace_platna_do) document.getElementById("meter-valid-until").value = draft.meter.kalibrace_platna_do;
    }}
    applyChecklistAnswers(draft.checklist);
    capturedPhotos = Array.isArray(draft.photos) ? draft.photos : [];
    renderPhotos();
    if (draft.signature) {{
      if (draft.signature.signer_name) document.getElementById("signer-name").value = draft.signature.signer_name;
      signatureStrokes = Array.isArray(draft.signature.strokes) ? draft.signature.strokes : [];
      redrawSignatureCanvas();
    }}
    const firstDict = Array.isArray(draft.voice_dictations) && draft.voice_dictations[0] ? draft.voice_dictations[0] : null;
    document.getElementById("voice-note-text").value = firstDict && firstDict.text_preview ? firstDict.text_preview : "";
    activeDraftSyncId = draft.client_sync_id || null;
    lastSavedSyncId = draft.client_sync_id || null;
    pendingAmendmentOf = draft.amendment_of_protocol_id || "";
    pendingAmendmentProtocolId = draft.protocol_id || "";
    formDirty = false;
    if (draft.spis_id) {{
      try {{ localStorage.setItem(LAST_SPIS_KEY, draft.spis_id); }} catch (_e) {{}}
    }}
  }}

  async function renderDraftsList() {{
    const box = document.getElementById("drafts-list");
    if (!box) return;
    const drafts = await idbAll("drafts");
    drafts.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
    box.innerHTML = "";
    if (drafts.length === 0) {{
      box.textContent = "Žádné uložené koncepty.";
      return;
    }}
    for (const d of drafts) {{
      const row = document.createElement("div");
      row.className = "draft-row";
      const noteText = (d.voice_dictations && d.voice_dictations[0] && d.voice_dictations[0].text_preview) || "";
      const checkedCount = Object.values(d.checklist || {{}}).filter((v) =>
        typeof v === "object" && v !== null ? Boolean(v.checked || v.defect || v.note) : Boolean(v)
      ).length;
      const info = document.createElement("div");
      info.textContent = `${{d.spis_id}} (${{d.dispatch_type || ""}}) · položek: ${{checkedCount}} · ${{noteText ? noteText.slice(0, 48) : "bez poznámky"}}`;
      const actions = document.createElement("div");
      actions.className = "row";
      const btnOpen = document.createElement("button");
      btnOpen.type = "button";
      btnOpen.className = "secondary";
      btnOpen.textContent = "Pokračovat v konceptu";
      btnOpen.addEventListener("click", () => {{
        applyDraftToForm(d);
        document.getElementById("sync-status").textContent = `Načten rozpracovaný koncept pro spis ${{d.spis_id}}.`;
      }});
      const btnDel = document.createElement("button");
      btnDel.type = "button";
      btnDel.className = "secondary";
      btnDel.textContent = "Smazat";
      btnDel.addEventListener("click", async () => {{
        await idbDelete("drafts", d.spis_id);
        if (d.client_sync_id) await idbDelete("sync_queue", d.client_sync_id);
        await renderDraftsList();
      }});
      actions.appendChild(btnOpen);
      actions.appendChild(btnDel);
      row.appendChild(info);
      row.appendChild(actions);
      box.appendChild(row);
    }}
  }}

  async function restoreDraftsAndActiveForm() {{
    const drafts = await idbAll("drafts");
    const queued = await idbAll("sync_queue");
    const bySpis = new Map();
    for (const d of drafts) {{
      if (d && d.spis_id) bySpis.set(d.spis_id, d);
    }}
    for (const q of queued) {{
      if (q && q.spis_id && !bySpis.has(q.spis_id)) {{
        await idbPut("drafts", q);
        bySpis.set(q.spis_id, q);
      }}
    }}
    await renderDraftsList();
    let preferredSpis = "";
    try {{ preferredSpis = localStorage.getItem(LAST_SPIS_KEY) || ""; }} catch (_e) {{}}
    let activeDraft = preferredSpis ? bySpis.get(preferredSpis) : null;
    if (!activeDraft && bySpis.size > 0) {{
      const all = Array.from(bySpis.values());
      all.sort((a, b) => String(b.updated_at || "").localeCompare(String(a.updated_at || "")));
      activeDraft = all[0];
    }}
    if (activeDraft) {{
      applyDraftToForm(activeDraft);
      document.getElementById("sync-status").textContent =
        `Obnoven rozpracovaný koncept pro spis ${{activeDraft.spis_id}} (${{activeDraft.client_sync_id}}).`;
    }}
  }}

  function showConflictBanner(body, item) {{
    conflictContext = {{ body, item }};
    const box = document.getElementById("conflict-box");
    const msg = document.getElementById("conflict-message");
    if (box && msg) {{
      msg.textContent = `Konflikt synchronizace (HTTP 409): ${{body && body.message ? body.message : "Obsah pod stejným klíčem byl změněn."}}`;
      box.style.display = "block";
    }}
  }}

  document.getElementById("btn-create-amendment").addEventListener("click", async () => {{
    if (!conflictContext) return;
    const details = (conflictContext.body && conflictContext.body.details) || {{}};
    pendingAmendmentOf = details.existing_protocol_id || `PROT-${{document.getElementById("spis-id").value.trim()}}`;
    pendingAmendmentProtocolId = details.suggested_amendment_protocol_id || `${{pendingAmendmentOf}}-DODATEK-${{Date.now()}}`;
    activeDraftSyncId = `dodatek-${{document.getElementById("spis-id").value.trim()}}-${{Date.now()}}`;
    formDirty = true;
    const box = document.getElementById("conflict-box");
    if (box) box.style.display = "none";
    document.getElementById("sync-status").textContent =
      `Připraven opravný dodatek ${{pendingAmendmentProtocolId}} k protokolu ${{pendingAmendmentOf}} — nyní klikněte na Synchronizovat.`;
  }});

  document.getElementById("btn-save-offline").addEventListener("click", async () => {{
    const {{ payload, updated }} = await saveOrUpdateDraftOffline();
    document.getElementById("sync-status").textContent = updated
      ? `Koncept pro spis ${{payload.spis_id}} aktualizován v ${{IDB_STORE_NAME}} (client_sync_id=${{payload.client_sync_id}}).`
      : `Koncept pro spis ${{payload.spis_id}} uložen offline do ${{IDB_STORE_NAME}} (client_sync_id=${{payload.client_sync_id}}).`;
  }});

  document.getElementById("btn-sync-now").addEventListener("click", async () => {{
    const status = document.getElementById("sync-status");
    const conflictBox = document.getElementById("conflict-box");
    if (conflictBox) conflictBox.style.display = "none";
    if (isOffline()) {{
      const {{ payload }} = await saveOrUpdateDraftOffline();
      status.textContent = `Bez signálu: koncept uložen do IndexedDB fronty (${{payload.client_sync_id}}).`;
      return;
    }}
    const queued = await idbAll("sync_queue");
    const toSend = [...queued];
    const currentForm = buildSyncPayload();
    const hasDraft = Boolean(
      currentForm.spis_id &&
      (formDirty ||
        currentForm.photos.length > 0 ||
        currentForm.signature.signature_svg ||
        currentForm.signature.signature_png_b64 ||
        Object.values(currentForm.checklist || {{}}).some((v) =>
          typeof v === "object" && v !== null ? Boolean(v.checked || v.defect || v.note) : Boolean(v)
        ) ||
        (currentForm.voice_dictations && currentForm.voice_dictations[0] &&
          (currentForm.voice_dictations[0].text_preview || currentForm.voice_dictations[0].audio_b64)))
    );
    const sameIdx = toSend.findIndex((q) => q.client_sync_id === currentForm.client_sync_id);
    if (sameIdx >= 0 && formDirty) {{
      toSend[sameIdx] = currentForm;
    }} else if (toSend.length === 0 || (hasDraft && sameIdx < 0)) {{
      toSend.push(currentForm);
    }}
    const results = [];
    for (const item of toSend) {{
      const res = await fetch("/api/teren/sync", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify(item)
      }});
      const body = await res.json();
      results.push({{ http_status: res.status, body }});
      if (res.status === 409) {{
        showConflictBanner(body, item);
        continue;
      }}
      const confirmedDurable = Boolean(
        res.ok && body && body.ok !== false && body.persisted !== false &&
        (body.protocol_sha256 || (body.sync && (body.sync.protocol_sha256 || (body.sync.results && body.sync.results.length > 0))))
      );
      if (confirmedDurable && item.client_sync_id) {{
        await idbDelete("sync_queue", item.client_sync_id);
        if (item.spis_id) {{
          await idbDelete("drafts", item.spis_id);
        }}
        if (item.client_sync_id === currentForm.client_sync_id) {{
          formDirty = false;
          activeDraftSyncId = null;
          pendingAmendmentOf = "";
          pendingAmendmentProtocolId = "";
        }}
      }}
    }}
    await renderDraftsList();
    status.textContent = JSON.stringify(results, null, 2);
  }});

  window.addEventListener("online", refreshNetworkBadge);
  window.addEventListener("offline", refreshNetworkBadge);
  if ("serviceWorker" in navigator) {{
    navigator.serviceWorker.register("/teren/sw.js", {{ scope: "/teren" }}).catch(() => {{}});
  }}
  renderChecklist();
  refreshNetworkBadge();
  restoreDraftsAndActiveForm().catch(() => {{}});
}})();
</script>
</body>
</html>
"""


def build_pwa_bundle() -> dict[str, str]:
    """Vrátí kompletní sadu artefaktů PWA balíčku."""
    return {
        "manifest.webmanifest": render_manifest_json(),
        "sw.js": render_service_worker_js(),
        "teren.html": render_mobile_html(),
        "offline.html": render_offline_fallback_html(),
    }


# --- Čistý Python generátor neměnného PDF v1.4 ------------------------------------------------

def _pdf_ascii_cz(text: str) -> str:
    """Převede text do deterministického ASCII pro Type1 Helvetica a escapuje závorky PDF."""
    normalized = unicodedata.normalize("NFKD", str(text))
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch) and 32 <= ord(ch) <= 126)
    return ascii_only.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_date_tag(iso_ts: str) -> str:
    cleaned = iso_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        dt = datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc_dt = dt.astimezone(timezone.utc)
    return f"D:{utc_dt.strftime('%Y%m%d%H%M%S')}Z"


def _build_pdf_v14_pages(lines: Sequence[tuple[bool, str]]) -> list[bytes]:
    """Rozdělí řádky protokolu na A4 PDF stránky a sestaví obsahové streamy."""
    max_lines_per_page = 48
    pages: list[bytes] = []
    chunks = [lines[i : i + max_lines_per_page] for i in range(0, len(lines), max_lines_per_page)] or [[]]

    for page_idx, chunk in enumerate(chunks, 1):
        ops: list[str] = [
            "BT",
            "/F2 13 Tf",
            "44 800 Td",
            f"({_pdf_ascii_cz(f'Polarita s.r.o. | Terenni protokol ({RELEASE_TAG}) | Strana {page_idx}/{len(chunks)}')}) Tj",
            "0 -22 Td",
        ]
        for is_bold, raw_line in chunk:
            font = "/F2" if is_bold else "/F1"
            size = "10" if is_bold else "9"
            ops.append(f"{font} {size} Tf")
            ops.append(f"({_pdf_ascii_cz(raw_line)}) Tj")
            ops.append("0 -14 Td")
        ops.append("ET")
        stream_bytes = ("\n".join(ops) + "\n").encode("ascii")
        pages.append(stream_bytes)
    return pages


def _wrap_pdf_lines(prefix: str, text: str, max_chars: int = 88) -> list[str]:
    """Rozdělí dlouhý text na čitelné PDF řádky bez oříznutí obsahu."""
    clean = " ".join(str(text or "").split())
    if not clean:
        return []
    first_budget = max(20, max_chars - len(prefix))
    words = clean.split(" ")
    out: list[str] = []
    cur = ""
    limit = first_budget
    lead = prefix
    for word in words:
        if not cur:
            if len(word) <= limit:
                cur = word
            else:
                out.append(lead + word[:limit])
                rest = word[limit:]
                lead = "  "
                limit = max(20, max_chars - len(lead))
                while len(rest) > limit:
                    out.append(lead + rest[:limit])
                    rest = rest[limit:]
                cur = rest
        elif len(cur) + 1 + len(word) <= limit:
            cur = f"{cur} {word}"
        else:
            out.append(lead + cur)
            lead = "  "
            limit = max(20, max_chars - len(lead))
            cur = word
    if cur:
        out.append(lead + cur)
    return out


def generate_immutable_protocol_pdf(protocol_doc: Mapping[str, Any]) -> tuple[bytes, str]:
    """Vygeneruje platný deterministický PDF v1.4 dokument a spočítá jeho SHA-256 otisk."""
    spis_id = str(protocol_doc.get("spis_id") or "")
    protocol_id = str(protocol_doc.get("protocol_id") or "")
    dispatch_type = str(protocol_doc.get("dispatch_type") or "")
    technician_id = str(protocol_doc.get("technician_id") or "")
    locked_at = str(protocol_doc.get("locked_at") or "2026-01-01T00:00:00+00:00")
    client_sync_id = str(protocol_doc.get("client_sync_id") or "")
    protocol_status = str(protocol_doc.get("protocol_status") or "LOCKED")
    amendment_of = str(protocol_doc.get("amendment_of_protocol_id") or "").strip()
    amendment_reason = str(protocol_doc.get("amendment_reason") or "").strip()
    top_defect_note = str(protocol_doc.get("defect_note") or "").strip()
    meter = protocol_doc.get("meter") or {}
    checklist = protocol_doc.get("checklist") or {}
    photos = protocol_doc.get("photos") or []
    signature = protocol_doc.get("signature") or {}
    dictations = protocol_doc.get("voice_dictations") or []

    lines: list[tuple[bool, str]] = [
        (True, f"Spis: {spis_id} | Protokol: {protocol_id} | Stav: {protocol_status}"),
        (False, f"Typ vyjezdu: {dispatch_type} | Technik ID: {technician_id} | Zamceno: {locked_at}"),
        (False, f"Idempotency / client_sync_id: {client_sync_id}"),
    ]
    if amendment_of:
        lines.append((True, f"Opravny dodatek k protokolu: {amendment_of}"))
        if amendment_reason:
            for ln in _wrap_pdf_lines("Duvod dodatku: ", amendment_reason):
                lines.append((False, ln))

    lines.extend([
        (True, "--- Meridlo a kalibracni zamek (M-08) ---"),
        (
            False,
            f"Ev. cislo: {meter.get('evidencni_cislo', '')} | Nazev: {meter.get('nazev', '')} | "
            f"Vyrobni c.: {meter.get('vyrobni_cislo', '')}",
        ),
        (
            False,
            f"Kalibracni list: {meter.get('kalibrace_cislo', '')} | Platna do: {meter.get('kalibrace_platna_do', '')} | "
            f"Paperless: {meter.get('paperless_url', '')}",
        ),
        (True, "--- Serverove overeny kontrolni seznam (checklist) ---"),
    ])

    collected_defects: list[tuple[str, str]] = []
    for item in checklist.get("items", []):
        item_id = str(item.get("id") or "")
        item_label = str(item.get("label") or "")
        item_note = str(item.get("defect_note") or item.get("note") or "").strip()
        is_defect = bool(
            item.get("has_defect")
            or str(item.get("result") or "").strip().upper() == "ZAVADA"
            or bool(str(item.get("defect_note") or "").strip())
            or (item_id == "poznamka_zavady" and bool(item_note))
        )
        if is_defect:
            lines.append((True, f"[ZAVADA] {item_id}: {item_label}"))
            detail_text = item_note or "Zaznamenana zavada bez doplnujiciho textu."
            for ln in _wrap_pdf_lines("  Popis zavady: ", detail_text):
                lines.append((False, ln))
            collected_defects.append((item_id, detail_text))
        elif item.get("checked"):
            lines.append((False, f"[OK] {item_id}: {item_label}"))
            if item_note:
                for ln in _wrap_pdf_lines("  Poznamka: ", item_note):
                    lines.append((False, ln))
        else:
            lines.append((False, f"[VOLITELNE] {item_id}: {item_label}"))

    if top_defect_note and all(top_defect_note != txt for _, txt in collected_defects):
        collected_defects.append(("defect_note", top_defect_note))

    lines.append((True, "--- Zjistene zavady a celkovy zaver ---"))
    if collected_defects:
        lines.append((True, f"Vysledek kontroly: ZJISTENY ZAVADY ({len(collected_defects)}) — neni bez zavad"))
        for idx, (def_id, def_text) in enumerate(collected_defects, 1):
            for ln in _wrap_pdf_lines(f"Zavada #{idx} [{def_id}]: ", def_text):
                lines.append((False, ln))
    else:
        lines.append((False, "Vysledek kontroly: Provedeno bez zapsane zavady."))

    lines.append((True, f"--- Fotodokumentace ({len(photos)} ks s GPS a SHA-256) ---"))
    for idx, photo in enumerate(photos, 1):
        gps = photo.get("gps") or {}
        lines.append(
            (
                False,
                f"#{idx} {photo.get('filename', '')} | GPS {gps.get('lat')},{gps.get('lon')} | "
                f"{photo.get('captured_at', '')} | sha256:{str(photo.get('sha256', ''))[:24]}...",
            )
        )

    lines.append((True, "--- Podpis prstem a predani ---"))
    lines.append(
        (
            False,
            f"Podepsal: {signature.get('signer_name', '')} | Cas: {signature.get('signed_at', '')} | "
            f"Format: {signature.get('format', '')} | sha256:{str(signature.get('signature_sha256', ''))[:24]}...",
        )
    )

    lines.append((True, f"--- Hlasove poznamky ({STT_ENGINE} / {AIRGAP_ZONE} / Kanal R={KANAL_R_MODE}) ---"))
    if dictations:
        for d in dictations:
            header_prefix = (
                f"Diktat {d.get('dictation_id', '')}: stav={d.get('queue_status', '')}, "
                f"kanal_r={d.get('kanal_r', KANAL_R_MODE)}, text="
            )
            preview = str(d.get("text_preview") or "").strip()
            if preview:
                for ln in _wrap_pdf_lines(header_prefix, preview):
                    lines.append((False, ln))
            else:
                lines.append((False, header_prefix + "(prazdne)"))
    else:
        lines.append((False, "Bez hlasove poznamky."))

    page_streams = _build_pdf_v14_pages(lines)

    # Sestavení PDF objektů:
    # 1: Catalog, 2: Pages, 3: Helvetica, 4: Helvetica-Bold, 5: Info, pak pro každou stránku (Page, ContentStream).
    objects: list[bytes] = []
    page_obj_nums: list[int] = []

    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    # Placeholder pro Pages objekt (index 1 -> objekt 2), doplníme po sestavení stránek.
    objects.append(b"")
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n")
    objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n")

    info_body = (
        f"5 0 obj\n"
        f"<< /Title ({_pdf_ascii_cz(f'Terenni protokol {spis_id}')}) "
        f"/Author ({_pdf_ascii_cz('Polarita s.r.o.')}) "
        f"/Subject ({_pdf_ascii_cz(f'Protokol {protocol_id} LOCKED')}) "
        f"/Producer ({_pdf_ascii_cz(f'Polarita Teren PWA {VERSION}')}) "
        f"/CreationDate ({_pdf_date_tag(locked_at)}) >>\n"
        f"endobj\n"
    ).encode("ascii")
    objects.append(info_body)

    next_obj_num = 6
    for stream_bytes in page_streams:
        page_num = next_obj_num
        content_num = next_obj_num + 1
        next_obj_num += 2
        page_obj_nums.append(page_num)

        page_obj = (
            f"{page_num} 0 obj\n"
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
            f"/Contents {content_num} 0 R >>\n"
            f"endobj\n"
        ).encode("ascii")
        content_obj = (
            f"{content_num} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        )
        objects.append(page_obj)
        objects.append(content_obj)

    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects[1] = f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_nums)} >>\nendobj\n".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_offset = len(out)
    total_objs = len(objects) + 1
    out.extend(f"xref\n0 {total_objs}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    out.extend(
        (
            f"trailer\n<< /Size {total_objs} /Root 1 0 R /Info 5 0 R >>\n"
            f"startxref\n{xref_offset}\n%%EOF\n"
        ).encode("ascii")
    )
    pdf_bytes = bytes(out)
    return pdf_bytes, hashlib.sha256(pdf_bytes).hexdigest()


# --- Synchronizační a validační jádro FieldPwaEngine ------------------------------------------

class FieldPwaEngine:
    """Serverové synchronizační jádro offline-first terénní PWA (M-13)."""

    def __init__(
        self,
        storage_dir: Path | str | None = None,
        *,
        paperless_consume_dir: Path | str | None = None,
        meters_catalog: Mapping[str, Mapping[str, Any]] | None = None,
        dispatches_catalog: Mapping[str, Mapping[str, Any]] | None = None,
        min_photos: int = MIN_PHOTOS_REQUIRED,
    ) -> None:
        if storage_dir is None:
            self._owned_tmp = tempfile.TemporaryDirectory(prefix="polarita_teren_pwa_")
            self.storage_dir = Path(self._owned_tmp.name)
        else:
            self._owned_tmp = None
            self.storage_dir = Path(storage_dir)

        self.min_photos = int(min_photos)
        self._lock = threading.RLock()
        self.spisy_dir = self.storage_dir / "spisy"
        env_paperless = os.environ.get("POLARITA_PAPERLESS_CONSUME_DIR", "").strip()
        if paperless_consume_dir is not None and str(paperless_consume_dir).strip():
            self.paperless_dir = Path(paperless_consume_dir)
        elif env_paperless:
            self.paperless_dir = Path(env_paperless)
        else:
            self.paperless_dir = self.storage_dir / "paperless_queue"
        self.parakeet_dir = self.storage_dir / "parakeet_queue"
        self.state_path = self.storage_dir / "pwa_state.json"

        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.spisy_dir.mkdir(parents=True, exist_ok=True)
        self.paperless_dir.mkdir(parents=True, exist_ok=True)
        self.parakeet_dir.mkdir(parents=True, exist_ok=True)

        self._state = self._load_state()
        if meters_catalog:
            for code, meter in meters_catalog.items():
                self.register_meter({**dict(meter), "evidencni_cislo": str(meter.get("evidencni_cislo") or code)})
        if dispatches_catalog:
            for spis_id, dispatch in dispatches_catalog.items():
                self.register_dispatch({**dict(dispatch), "spis_id": str(dispatch.get("spis_id") or spis_id)})

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {
            "version": VERSION,
            "meters": {},
            "dispatches": {},
            "sync_records": {},
            "locked_protocols": {},
            "spis_documents": {},
            "paperless_documents": {},
            "parakeet_jobs": {},
        }

    def _save_state(self) -> None:
        _atomic_write_json(self.state_path, self._state)

    def register_meter(self, meter: Mapping[str, Any]) -> dict[str, Any]:
        code = str(meter.get("evidencni_cislo") or "").strip().upper()
        if not code:
            raise FieldPwaError(400, "NEPLATNE_MERIDLO", "Chybí evidenční číslo měřidla.")
        record = dict(meter)
        record["evidencni_cislo"] = code
        with self._lock:
            self._state["meters"][code] = record
            self._save_state()
        return record

    def register_dispatch(self, dispatch: Mapping[str, Any]) -> dict[str, Any]:
        spis_id = str(dispatch.get("spis_id") or "").strip().upper()
        if not SPIS_RE.fullmatch(spis_id):
            raise FieldPwaError(400, "NEPLATNY_SPIS", f"Neplatné číslo spisu: {spis_id!r}.")
        dispatch_type = str(dispatch.get("dispatch_type") or "").strip()
        if dispatch_type not in CHECKLIST_TEMPLATES:
            raise FieldPwaError(400, "NEPLATNY_TYP_VYJEZDU", f"Neznámý typ výjezdu: {dispatch_type!r}.")
        record = dict(dispatch)
        record["spis_id"] = spis_id
        with self._lock:
            self._state["dispatches"][spis_id] = record
            self._save_state()
        return record

    def get_checklist_template(self, dispatch_type: str) -> list[dict[str, Any]]:
        if dispatch_type not in CHECKLIST_TEMPLATES:
            raise FieldPwaError(
                422,
                "CHECKLIST_NEKOMPLETNI",
                f"Neznámý typ výjezdu {dispatch_type!r} nemá definovaný kontrolní seznam.",
                details={"dispatch_type": dispatch_type, "allowed_types": sorted(CHECKLIST_TEMPLATES)},
            )
        return [dict(item) for item in CHECKLIST_TEMPLATES[dispatch_type]]

    def download_daily_dispatches(
        self,
        technician_id: str,
        *,
        target_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Ranní stažení denních výjezdů do offline cache a IndexedDB `polarita_field_pwa_v1`."""
        tech = str(technician_id or "").strip()
        if not tech:
            raise FieldPwaError(400, "TECHNIK_CHYBI", "Chybí identifikátor technika.")
        ref_day = _parse_iso_date(target_date, "target_date").isoformat() if target_date else _prague_today().isoformat()

        dispatches: list[dict[str, Any]] = []
        with self._lock:
            items_snapshot = sorted(self._state["dispatches"].items())
            for spis_id, rec in items_snapshot:
                rec_tech = str(rec.get("technician_id") or "").strip()
                rec_date = str(rec.get("scheduled_date") or ref_day).strip()
                if rec_tech and rec_tech != tech:
                    continue
                if target_date is not None and rec_date != ref_day:
                    continue
                meter_code = str(rec.get("meter_code") or "").strip().upper()
                meter_snapshot = self._state["meters"].get(meter_code) if meter_code else None
                dispatches.append(
                    {
                        **rec,
                        "spis_id": spis_id,
                        "checklist_template": self.get_checklist_template(rec["dispatch_type"]),
                        "meter_snapshot": dict(meter_snapshot) if meter_snapshot else None,
                        "min_photos": max(self.min_photos, int(rec.get("min_photos") or self.min_photos)),
                    }
                )

        return {
            "technician_id": tech,
            "date": ref_day,
            "pwa_idb_name": PWA_IDB_NAME,
            "cache_name": PWA_CACHE_NAME,
            "version": VERSION,
            "kanal_r": KANAL_R_MODE,
            "offline_ready": True,
            "dispatches": dispatches,
            "checklist_templates": {k: [dict(x) for x in v] for k, v in CHECKLIST_TEMPLATES.items()},
        }

    def validate_checklist(
        self,
        dispatch_type: str,
        checklist_answers: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None,
    ) -> dict[str, Any]:
        """Serverově vynutí kompletnost povinných položek kontrolního seznamu."""
        template = self.get_checklist_template(dispatch_type)
        if checklist_answers is None:
            raise FieldPwaError(
                422,
                "CHECKLIST_NEKOMPLETNI",
                "Kontrolní seznam nebyl vyplněn.",
                details={"dispatch_type": dispatch_type, "missing_items": [i["id"] for i in template if i["required"]]},
            )

        answers_map: dict[str, Any] = {}
        if isinstance(checklist_answers, Mapping):
            answers_map = {str(k): v for k, v in checklist_answers.items()}
        elif isinstance(checklist_answers, Sequence) and not isinstance(checklist_answers, (str, bytes)):
            for entry in checklist_answers:
                if isinstance(entry, Mapping) and entry.get("id"):
                    has_rich_fields = any(
                        k in entry for k in ("note", "defect_note", "zavada", "defect", "has_defect", "result", "status", "text")
                    )
                    answers_map[str(entry["id"])] = (
                        dict(entry)
                        if has_rich_fields
                        else entry.get("checked", entry.get("ok", entry.get("value")))
                    )
        else:
            raise FieldPwaError(
                422,
                "CHECKLIST_NEKOMPLETNI",
                "Neplatný formát kontrolního seznamu.",
                details={"dispatch_type": dispatch_type},
            )

        missing_items: list[str] = []
        evaluated_items: list[dict[str, Any]] = []
        defects: list[dict[str, str]] = []
        for item in template:
            item_id = item["id"]
            raw_val = answers_map.get(item_id)
            if isinstance(raw_val, Mapping):
                note = str(
                    raw_val.get("defect_note")
                    or raw_val.get("zavada")
                    or raw_val.get("note")
                    or raw_val.get("text")
                    or ""
                ).strip()
                raw_status = str(raw_val.get("result") or raw_val.get("status") or "").strip().upper()
                explicit_defect = raw_val.get("defect") if "defect" in raw_val else raw_val.get("has_defect")
                has_defect = bool(
                    explicit_defect is True
                    or str(raw_val.get("defect_note") or "").strip()
                    or str(raw_val.get("zavada") or "").strip()
                    or raw_status in {"ZAVADA", "ZÁVADA", "DEFECT", "NOK", "FAIL", "NEVYHOVUJE"}
                    or (item_id == "poznamka_zavady" and bool(note) and explicit_defect is not False)
                )
                checked = bool(raw_val.get("checked") or raw_val.get("ok") or has_defect or bool(note))
            elif isinstance(raw_val, str):
                note = raw_val.strip()
                checked = bool(note)
                has_defect = bool(note) and (item_id == "poznamka_zavady" or "zavad" in item_id.lower())
            else:
                checked = bool(raw_val)
                note = ""
                has_defect = False

            if item["required"] and not checked:
                missing_items.append(item_id)
            if has_defect:
                defects.append({"id": item_id, "label": item["label"], "note": note})
            evaluated_items.append(
                {
                    "id": item_id,
                    "label": item["label"],
                    "required": item["required"],
                    "checked": checked,
                    "has_defect": has_defect,
                    "result": "ZAVADA" if has_defect else ("OK" if checked else "VOLITELNE"),
                    "note": note,
                    "defect_note": note if has_defect else "",
                }
            )

        if missing_items:
            raise FieldPwaError(
                422,
                "CHECKLIST_NEKOMPLETNI",
                f"Protokol nelze uzamknout: chybí povinné položky checklistu ({', '.join(missing_items)}).",
                details={
                    "dispatch_type": dispatch_type,
                    "missing_items": missing_items,
                },
            )

        return {
            "dispatch_type": dispatch_type,
            "completed_required": sum(1 for i in evaluated_items if i["required"] and i["checked"]),
            "total_required": sum(1 for i in evaluated_items if i["required"]),
            "has_defects": bool(defects),
            "defects_count": len(defects),
            "defects": defects,
            "items": evaluated_items,
        }

    def validate_calibration_lock(
        self,
        meter_input: Mapping[str, Any] | str | None,
        *,
        reference_date: date | str | None = None,
    ) -> dict[str, Any]:
        """Tvrdý kalibrační zámek propojený s evidencí měřidel z M-08 (`HTTP 422 KALIBRACE_PROPADLA`)."""
        if meter_input is None:
            raise FieldPwaError(
                422,
                "KALIBRACE_PROPADLA",
                "K výjezdu není přiřazeno měřidlo s platnou kalibrací.",
                details={"reason": "missing_meter"},
            )

        if isinstance(meter_input, str):
            code = meter_input.strip().upper()
            payload_meter: dict[str, Any] = {"evidencni_cislo": code}
        elif isinstance(meter_input, Mapping):
            payload_meter = dict(meter_input)
            code = str(payload_meter.get("evidencni_cislo") or payload_meter.get("meter_code") or "").strip().upper()
        else:
            raise FieldPwaError(422, "KALIBRACE_PROPADLA", "Neplatný údaj měřidla.")

        if not code:
            raise FieldPwaError(422, "KALIBRACE_PROPADLA", "Chybí evidenční číslo měřidla.")

        # Serverový katalog M-08 je jediným zdrojem pravdy; neznámé měřidlo se vždy odmítá.
        with self._lock:
            catalog_meter = self._state["meters"].get(code)
        if not catalog_meter:
            raise FieldPwaError(
                422,
                "KALIBRACE_PROPADLA",
                f"Neznámé měřidlo {code}: není evidováno v serverovém katalogu měřidel.",
                details={"evidencni_cislo": code, "reason": "unknown_meter"},
            )
        merged = dict(catalog_meter)
        merged["evidencni_cislo"] = code

        stav = str(merged.get("stav") or "aktivni").strip().lower()
        kal_cislo = str(merged.get("kalibrace_cislo") or "").strip()
        platna_do = _parse_iso_date(merged.get("kalibrace_platna_do"), "kalibrace_platna_do")
        ref_day = _parse_iso_date(reference_date, "reference_date") if reference_date else _prague_today()

        if stav != "aktivni":
            raise FieldPwaError(
                422,
                "KALIBRACE_PROPADLA",
                f"Měřidlo {code} je ve stavu '{stav}' a nesmí být použito k uzavření protokolu.",
                details={
                    "evidencni_cislo": code,
                    "stav": stav,
                    "kalibrace_cislo": kal_cislo,
                    "kalibrace_platna_do": platna_do.isoformat(),
                },
            )

        if platna_do < ref_day:
            raise FieldPwaError(
                422,
                "KALIBRACE_PROPADLA",
                f"Kalibrace měřidla {code} ({kal_cislo or 'bez čísla'}) expirovala dne {platna_do.isoformat()}.",
                details={
                    "evidencni_cislo": code,
                    "kalibrace_cislo": kal_cislo,
                    "kalibrace_platna_do": platna_do.isoformat(),
                    "reference_date": ref_day.isoformat(),
                },
            )

        return {
            "evidencni_cislo": code,
            "nazev": str(merged.get("nazev") or ""),
            "vyrobni_cislo": str(merged.get("vyrobni_cislo") or ""),
            "stav": stav,
            "kalibrace_cislo": kal_cislo,
            "kalibrace_platna_do": platna_do.isoformat(),
            "paperless_doc_id": merged.get("paperless_doc_id"),
            "paperless_url": str(merged.get("paperless_url") or ""),
        }

    def _validate_photos_with_bytes(
        self,
        photos: Sequence[Mapping[str, Any]] | None,
        *,
        min_required: int | None = None,
    ) -> tuple[list[dict[str, Any]], list[bytes]]:
        """Ověří fotky a vrátí dvojici `(metadata, surove_bajty)` pro trvalé uložení originálů."""
        needed = self.min_photos if min_required is None else max(self.min_photos, int(min_required))
        photo_list = list(photos or [])
        if len(photo_list) < needed:
            raise FieldPwaError(
                422,
                "FOTODOKUMENTACE_NEKOMPLETNI",
                f"Vyžadováno minimálně {needed} fotografií s GPS a časovou stopou, dodáno {len(photo_list)}.",
                details={"required": needed, "received": len(photo_list)},
            )

        validated: list[dict[str, Any]] = []
        raw_blobs: list[bytes] = []
        for idx, raw_photo in enumerate(photo_list, 1):
            if not isinstance(raw_photo, Mapping):
                raise FieldPwaError(
                    422,
                    "FOTODOKUMENTACE_NEKOMPLETNI",
                    f"Fotografie #{idx} nemá platnou strukturu.",
                    details={"photo_index": idx},
                )
            filename = str(raw_photo.get("filename") or f"foto-{idx:02d}.jpg").strip()
            captured_at = _parse_iso_timestamp(raw_photo.get("captured_at"), f"photos[{idx}].captured_at")

            gps = raw_photo.get("gps")
            if not isinstance(gps, Mapping):
                raise FieldPwaError(
                    422,
                    "FOTODOKUMENTACE_NEKOMPLETNI",
                    f"Fotografie #{idx} ({filename}) postrádá GPS souřadnice.",
                    details={"photo_index": idx, "filename": filename},
                )
            try:
                lat = float(gps["lat"])
                lon = float(gps["lon"])
            except (KeyError, TypeError, ValueError):
                raise FieldPwaError(
                    422,
                    "FOTODOKUMENTACE_NEKOMPLETNI",
                    f"Fotografie #{idx} ({filename}) má neplatné GPS souřadnice.",
                    details={"photo_index": idx, "filename": filename},
                ) from None
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                raise FieldPwaError(
                    422,
                    "FOTODOKUMENTACE_NEKOMPLETNI",
                    f"GPS souřadnice fotografie #{idx} jsou mimo rozsah.",
                    details={"photo_index": idx, "lat": lat, "lon": lon},
                )

            raw_b64 = raw_photo.get("content_b64")
            raw_bytes = raw_photo.get("content_bytes")
            declared_sha = str(raw_photo.get("sha256") or "").strip().lower()

            if isinstance(raw_bytes, (bytes, bytearray)) and len(raw_bytes) > 0:
                payload_bytes = bytes(raw_bytes)
                computed_sha = hashlib.sha256(payload_bytes).hexdigest()
                size_bytes = len(payload_bytes)
            elif isinstance(raw_b64, str) and raw_b64.strip():
                payload_bytes = _decode_b64_bytes(
                    raw_b64,
                    f"photos[{idx}].content_b64",
                    "FOTODOKUMENTACE_NEKOMPLETNI",
                )
                computed_sha = hashlib.sha256(payload_bytes).hexdigest()
                size_bytes = len(payload_bytes)
            else:
                raise FieldPwaError(
                    422,
                    "FOTODOKUMENTACE_NEKOMPLETNI",
                    f"Fotografie #{idx} ({filename}) neobsahuje binární obsah (content_b64 / content_bytes).",
                    details={"photo_index": idx, "filename": filename},
                )

            if declared_sha:
                if not SHA256_RE.fullmatch(declared_sha) or declared_sha != computed_sha:
                    raise FieldPwaError(
                        422,
                        "FOTODOKUMENTACE_NEKOMPLETNI",
                        f"SHA-256 otisk fotografie #{idx} ({filename}) nesouhlasí s obsahem.",
                        details={
                            "photo_index": idx,
                            "declared_sha256": declared_sha,
                            "computed_sha256": computed_sha,
                        },
                    )

            validated.append(
                {
                    "index": idx,
                    "filename": filename,
                    "captured_at": captured_at,
                    "gps": {
                        "lat": round(lat, 6),
                        "lon": round(lon, 6),
                        "accuracy_m": float(gps.get("accuracy_m", 10.0)),
                    },
                    "sha256": computed_sha,
                    "size_bytes": size_bytes,
                }
            )
            raw_blobs.append(payload_bytes)
        return validated, raw_blobs

    def validate_photos(
        self,
        photos: Sequence[Mapping[str, Any]] | None,
        *,
        min_required: int | None = None,
    ) -> list[dict[str, Any]]:
        """Ověří počet fotek, GPS souřadnice, časovou stopu a spočítá SHA-256 každé fotky."""
        validated, _blobs = self._validate_photos_with_bytes(photos, min_required=min_required)
        return validated

    def _validate_signature_with_payload(
        self, signature: Mapping[str, Any] | None
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Ověří ruční podpis prstem a vrátí `(metadata, surova_data)` pro trvalé uložení originálu."""
        if not isinstance(signature, Mapping):
            raise FieldPwaError(
                422,
                "PODPIS_CHYBI",
                "Chybí předávací podpis prstem.",
            )
        signer_name = str(signature.get("signer_name") or "").strip()
        if not signer_name:
            raise FieldPwaError(
                422,
                "PODPIS_CHYBI",
                "Chybí jméno podepisující osoby u podpisu prstem.",
            )
        signed_at = _parse_iso_timestamp(signature.get("signed_at") or _now_prague_iso(), "signature.signed_at")
        svg = str(signature.get("signature_svg") or "").strip()
        png_b64 = str(signature.get("signature_png_b64") or "").strip()
        raw_strokes = signature.get("strokes")
        strokes = raw_strokes if isinstance(raw_strokes, list) else []

        if svg and UNSAFE_SVG_RE.search(svg):
            raise FieldPwaError(
                422,
                "PODPIS_CHYBI",
                "Podpis SVG obsahuje nepovolený aktivní obsah.",
            )

        has_svg = bool(svg and "<svg" in svg.lower() and ("<path" in svg.lower() or "<polyline" in svg.lower()))
        has_png = False
        png_bytes = b""
        if png_b64:
            png_bytes = _decode_b64_bytes(png_b64, "signature.signature_png_b64", "PODPIS_CHYBI")
            has_png = len(png_bytes) > 0

        if not has_svg and not has_png:
            raise FieldPwaError(
                422,
                "PODPIS_CHYBI",
                "Podpis prstem musí obsahovat platný vektor (`signature_svg`) nebo PNG obrázek (`signature_png_b64`).",
            )

        hash_source = svg.encode("utf-8") if has_svg else png_bytes
        if has_svg and has_png:
            fmt = "svg+png"
            hash_source = svg.encode("utf-8") + b"|" + png_bytes
        elif has_svg:
            fmt = "svg"
        else:
            fmt = "png"

        meta = {
            "signer_name": signer_name,
            "signed_at": signed_at,
            "format": fmt,
            "has_svg": has_svg,
            "has_png": has_png,
            "signature_sha256": hashlib.sha256(hash_source).hexdigest(),
        }
        raw_payload = {
            "signature_svg": svg if has_svg else "",
            "signature_png_bytes": png_bytes if has_png else b"",
            "strokes": strokes,
        }
        return meta, raw_payload

    def validate_signature(self, signature: Mapping[str, Any] | None) -> dict[str, Any]:
        """Ověří ruční podpis prstem (`signature_svg` nebo `signature_png_b64`) a spočítá SHA-256."""
        meta, _raw = self._validate_signature_with_payload(signature)
        return meta

    def validate_voice_dictations(
        self,
        dictations: Sequence[Mapping[str, Any]] | None,
        *,
        spis_id: str,
        protocol_id: str,
    ) -> list[dict[str, Any]]:
        """Validuje offline hlasové diktáty a vynutí `Kanál R = FAIL_CLOSED` + cíl `Parakeet` v `sandbox_airgap`."""
        normalized: list[dict[str, Any]] = []
        for idx, raw in enumerate(dictations or [], 1):
            if not isinstance(raw, Mapping):
                raise FieldPwaError(
                    422,
                    "KANAL_R_FAIL_CLOSED",
                    f"Hlasová poznámka #{idx} má neplatný formát.",
                )

            # Tvrdá ochrana Kanál R = FAIL_CLOSED (zákaz emoční / biometrické analýzy).
            kanal_r_val = str(raw.get("kanal_r") or KANAL_R_MODE).strip().upper()
            if kanal_r_val != KANAL_R_MODE:
                raise FieldPwaError(
                    422,
                    "KANAL_R_FAIL_CLOSED",
                    f"Kanál R musí být vždy {KANAL_R_MODE}; hodnota {kanal_r_val!r} je zakázána.",
                    details={"dictation_index": idx, "kanal_r": kanal_r_val},
                )
            for key in FORBIDDEN_KANAL_R_KEYS:
                if raw.get(key):
                    raise FieldPwaError(
                        422,
                        "KANAL_R_FAIL_CLOSED",
                        f"Kanál R = FAIL_CLOSED: nepovolený příznak `{key}` v diktátu #{idx}.",
                        details={"dictation_index": idx, "forbidden_key": key},
                    )

            dictation_id = _validate_safe_id(
                raw.get("dictation_id") or f"{protocol_id}-dict-{idx:02d}",
                f"voice_dictations[{idx}].dictation_id",
            )
            mode = str(raw.get("mode") or "offline_parakeet_queue").strip()
            audio_b64 = str(raw.get("audio_b64") or "").strip()
            audio_sha256 = ""
            audio_size_bytes = 0
            if audio_b64:
                audio_bytes = _decode_b64_bytes(audio_b64, f"voice_dictations[{idx}].audio_b64", "KANAL_R_FAIL_CLOSED")
                audio_sha256 = hashlib.sha256(audio_bytes).hexdigest()
                audio_size_bytes = len(audio_bytes)

            normalized.append(
                {
                    "dictation_id": dictation_id,
                    "spis_id": spis_id,
                    "protocol_id": protocol_id,
                    "mode": mode,
                    "target_engine": STT_ENGINE,
                    "target_zone": AIRGAP_ZONE,
                    "kokpit_hlas_route": KOKPIT_HLAS_ROUTE,
                    "kanal_r": KANAL_R_MODE,
                    "kanal_r_evaluated": False,
                    "queue_status": "QUEUED_FOR_PARAKEET" if mode.startswith("offline") else "READY_KOKPIT_HLAS",
                    "text_preview": str(raw.get("text_preview") or "").strip(),
                    "audio_sha256": audio_sha256,
                    "audio_size_bytes": audio_size_bytes,
                    "audio_b64": audio_b64,
                }
            )
        return normalized

    @staticmethod
    def _compute_sync_payload_fingerprint(payload: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
        """Spočítá deterministický otisk obsahu synchronizační dávky a otisky dílčích sekcí."""
        spis_id = str(payload.get("spis_id") or "").strip().upper()
        protocol_id = str(payload.get("protocol_id") or (f"PROT-{spis_id}" if spis_id else "")).strip()
        meter_in = payload.get("meter") or payload.get("meter_code")
        if isinstance(meter_in, Mapping):
            meter_code = str(meter_in.get("evidencni_cislo") or meter_in.get("meter_code") or "").strip().upper()
        else:
            meter_code = str(meter_in or "").strip().upper()

        norm_photos: list[dict[str, Any]] = []
        for idx, ph in enumerate(payload.get("photos") or [], 1):
            if not isinstance(ph, Mapping):
                norm_photos.append({"index": idx, "raw": str(ph)})
                continue
            sha = str(ph.get("sha256") or "").strip().lower()
            if not sha:
                raw_bytes = ph.get("content_bytes")
                raw_b64 = ph.get("content_b64")
                if isinstance(raw_bytes, (bytes, bytearray)):
                    sha = hashlib.sha256(bytes(raw_bytes)).hexdigest()
                elif isinstance(raw_b64, str) and raw_b64.strip():
                    sha = hashlib.sha256(raw_b64.strip().encode("utf-8")).hexdigest()
            norm_photos.append(
                {
                    "filename": str(ph.get("filename") or f"foto-{idx:02d}.jpg").strip(),
                    "captured_at": str(ph.get("captured_at") or "").strip(),
                    "gps": ph.get("gps") if isinstance(ph.get("gps"), Mapping) else {},
                    "sha256": sha,
                }
            )

        sig_in = payload.get("signature") if isinstance(payload.get("signature"), Mapping) else {}
        norm_sig = {
            "signer_name": str(sig_in.get("signer_name") or "").strip(),
            "signed_at": str(sig_in.get("signed_at") or "").strip(),
            "signature_svg": str(sig_in.get("signature_svg") or "").strip(),
            "signature_png_b64": str(sig_in.get("signature_png_b64") or "").strip(),
        }

        norm_dictations: list[dict[str, Any]] = []
        for d in payload.get("voice_dictations") or []:
            if not isinstance(d, Mapping):
                norm_dictations.append({"raw": str(d)})
                continue
            audio_b64 = str(d.get("audio_b64") or "").strip()
            norm_dictations.append(
                {
                    "dictation_id": str(d.get("dictation_id") or "").strip(),
                    "mode": str(d.get("mode") or "offline_parakeet_queue").strip(),
                    "kanal_r": str(d.get("kanal_r") or KANAL_R_MODE).strip().upper(),
                    "text_preview": str(d.get("text_preview") or "").strip(),
                    "audio_sha256": hashlib.sha256(audio_b64.encode("utf-8")).hexdigest() if audio_b64 else "",
                }
            )

        sections = {
            "header": {
                "spis_id": spis_id,
                "protocol_id": protocol_id,
                "dispatch_type": str(payload.get("dispatch_type") or "").strip(),
                "technician_id": str(payload.get("technician_id") or "3403").strip(),
                "is_practice": bool(payload.get("is_practice")),
                "amendment_of_protocol_id": str(payload.get("amendment_of_protocol_id") or "").strip(),
                "amendment_reason": str(payload.get("amendment_reason") or "").strip(),
            },
            "meter": {"evidencni_cislo": meter_code},
            "checklist": payload.get("checklist"),
            "defect_note": str(payload.get("defect_note") or payload.get("poznamka_zavady") or "").strip(),
            "photos": norm_photos,
            "signature": norm_sig,
            "voice_dictations": norm_dictations,
        }
        section_hashes = {k: _canonical_json_sha256(v) for k, v in sections.items()}
        overall = _canonical_json_sha256(section_hashes)
        return overall, section_hashes

    def _process_single_sync(
        self,
        payload: Mapping[str, Any],
        *,
        server_today: date | str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            client_sync_id = str(payload.get("client_sync_id") or payload.get("idempotency_key") or "").strip()
            idempotency_key = str(payload.get("idempotency_key") or client_sync_id).strip()
            if not idempotency_key:
                raise FieldPwaError(
                    422,
                    "IDEMPOTENCY_KEY_CHYBI",
                    "Chybí `client_sync_id` nebo `idempotency_key` pro idempotentní synchronizaci.",
                )

            incoming_fp, incoming_sections = self._compute_sync_payload_fingerprint(payload)

            # 1. Idempotence vs. konflikt obsahu pod stejným klíčem:
            #    Shodný obsah -> HTTP 200 deduplicated=True; změněný obsah -> HTTP 409 IDEMPOTENCY_CONFLICT!
            existing = self._state["sync_records"].get(idempotency_key)
            if existing is not None:
                stored_fp = str(existing.get("payload_fingerprint") or "")
                stored_sections = existing.get("payload_section_hashes") or {}
                if stored_fp and stored_fp != incoming_fp:
                    changed_fields = [
                        k for k, v in incoming_sections.items()
                        if stored_sections.get(k) != v
                    ]
                    existing_proto_id = str(existing.get("protocol_id") or "")
                    raise FieldPwaError(
                        409,
                        "IDEMPOTENCY_CONFLICT",
                        (
                            f"Konflikt idempotency klíče '{idempotency_key}': obsah protokolu {existing_proto_id} "
                            f"byl změněn ({', '.join(changed_fields) or 'obsah'}). "
                            "Původní uzamčený záznam nelze tiše přepsat — založte opravný dodatek s novým klíčem."
                        ),
                        details={
                            "idempotency_key": idempotency_key,
                            "existing_protocol_id": existing_proto_id,
                            "existing_sha256": existing.get("protocol_sha256", ""),
                            "existing_payload_fingerprint": stored_fp,
                            "incoming_payload_fingerprint": incoming_fp,
                            "changed_fields": changed_fields,
                            "suggested_action": "CREATE_AMENDMENT",
                            "suggested_amendment_protocol_id": f"{existing_proto_id}-DODATEK-1",
                            "amendment_hint": "Odešlete nový požadavek s novým idempotency_key a polem amendment_of_protocol_id.",
                        },
                    )
                return {
                    **existing,
                    "deduplicated": True,
                }

            spis_id = str(payload.get("spis_id") or "").strip().upper()
            if not SPIS_RE.fullmatch(spis_id):
                raise FieldPwaError(
                    422,
                    "NEPLATNY_SPIS",
                    f"Neplatné číslo spisu: {spis_id!r} (očekáváno POL-RRRR-NNNNN).",
                    details={"spis_id": spis_id},
                )

            protocol_id = _validate_safe_id(
                payload.get("protocol_id") or f"PROT-{spis_id}",
                "protocol_id",
            )
            # Neměnnost: pokud je protokol už LOCKED pod jiným idempotency klíčem, odmítni přepis.
            if protocol_id in self._state["locked_protocols"]:
                raise FieldPwaError(
                    409,
                    "PROTOKOL_UZAMCEN",
                    f"Protokol {protocol_id} je již ve stavu LOCKED a nelze jej změnit.",
                    details={
                        "protocol_id": protocol_id,
                        "existing_sha256": self._state["locked_protocols"][protocol_id]["protocol_sha256"],
                    },
                )

            dispatch_type = str(payload.get("dispatch_type") or "").strip()
            technician_id = str(payload.get("technician_id") or "3403").strip()
            locked_at = str(payload.get("locked_at") or payload.get("completed_at") or _now_prague_iso()).strip()
            ref_date = server_today if server_today is not None else _prague_today()

            # 2. Kompletní deterministická validace před jakýmkoliv zápisem (fail-closed).
            checklist_res = self.validate_checklist(dispatch_type, payload.get("checklist"))
            meter_res = self.validate_calibration_lock(
                payload.get("meter") or payload.get("meter_code"),
                reference_date=ref_date,
            )
            raw_min_photos = payload.get("min_photos")
            if raw_min_photos is None:
                effective_min_photos = self.min_photos
            else:
                try:
                    effective_min_photos = max(self.min_photos, int(raw_min_photos))
                except (TypeError, ValueError):
                    raise FieldPwaError(
                        422,
                        "FOTODOKUMENTACE_NEKOMPLETNI",
                        "Neplatná hodnota parametru min_photos.",
                    ) from None
            photos_res, photo_blobs = self._validate_photos_with_bytes(
                payload.get("photos"), min_required=effective_min_photos
            )
            signature_res, signature_raw = self._validate_signature_with_payload(payload.get("signature"))
            dictations_res = self.validate_voice_dictations(
                payload.get("voice_dictations"),
                spis_id=spis_id,
                protocol_id=protocol_id,
            )

            is_practice = bool(payload.get("is_practice"))
            amendment_of_protocol_id = ""
            raw_amendment = str(payload.get("amendment_of_protocol_id") or "").strip()
            if raw_amendment:
                amendment_of_protocol_id = _validate_safe_id(raw_amendment, "amendment_of_protocol_id")
            amendment_reason = str(payload.get("amendment_reason") or "").strip()
            top_defect_note = str(payload.get("defect_note") or payload.get("poznamka_zavady") or "").strip()

            # 3. Generování deterministického neměnného PDF v1.4 protokolu.
            protocol_doc = {
                "protocol_id": protocol_id,
                "spis_id": spis_id,
                "dispatch_type": dispatch_type,
                "technician_id": technician_id,
                "client_sync_id": client_sync_id,
                "idempotency_key": idempotency_key,
                "protocol_status": "PRACTICE" if is_practice else "LOCKED",
                "is_practice": is_practice,
                "amendment_of_protocol_id": amendment_of_protocol_id,
                "amendment_reason": amendment_reason,
                "defect_note": top_defect_note,
                "locked_at": locked_at,
                "meter": meter_res,
                "checklist": checklist_res,
                "photos": photos_res,
                "signature": signature_res,
                "voice_dictations": [
                    {k: v for k, v in d.items() if k != "audio_b64"} for d in dictations_res
                ],
                "kanal_r": KANAL_R_MODE,
            }
            pdf_bytes, protocol_sha256 = generate_immutable_protocol_pdf(protocol_doc)

            # 4. Zápis PDF, originálních fotografií a podpisu do `/spisy` (příp. oddělené cvičné složky).
            paperless_doc_ref = f"PLX-{spis_id}-{protocol_sha256[:12]}" if not is_practice else ""
            if is_practice:
                practice_root = self.storage_dir / "cvicne"
                practice_root.mkdir(parents=True, exist_ok=True)
                spis_folder = _ensure_within_base(practice_root, practice_root / spis_id)
                spis_pdf_path = _ensure_within_base(practice_root, spis_folder / f"protokol-{protocol_id}.pdf")
                spis_meta_path = _ensure_within_base(practice_root, spis_folder / f"protokol-{protocol_id}.json")
                spis_stream_path = _ensure_within_base(practice_root, spis_folder / "stream.jsonl")
                attachments_dir = _ensure_within_base(practice_root, spis_folder / f"prilohy-{protocol_id}")
                base_for_att = practice_root
            else:
                spis_folder = _ensure_within_base(self.spisy_dir, self.spisy_dir / spis_id)
                spis_pdf_path = _ensure_within_base(self.spisy_dir, spis_folder / f"protokol-{protocol_id}.pdf")
                spis_meta_path = _ensure_within_base(self.spisy_dir, spis_folder / f"protokol-{protocol_id}.json")
                spis_stream_path = _ensure_within_base(self.spisy_dir, spis_folder / "stream.jsonl")
                attachments_dir = _ensure_within_base(self.spisy_dir, spis_folder / f"prilohy-{protocol_id}")
                base_for_att = self.spisy_dir

            paperless_pdf_path: Path | None = None
            paperless_meta_path: Path | None = None
            if not is_practice:
                paperless_pdf_path = _ensure_within_base(self.paperless_dir, self.paperless_dir / f"{paperless_doc_ref}.pdf")
                paperless_meta_path = _ensure_within_base(
                    self.paperless_dir, self.paperless_dir / f"{paperless_doc_ref}.meta.json"
                )

            parakeet_targets: list[tuple[dict[str, Any], Path, Path | None]] = []
            for d in dictations_res:
                job_ref = d["dictation_id"]
                job_meta_path = _ensure_within_base(self.parakeet_dir, self.parakeet_dir / f"{job_ref}.json")
                job_audio_path = (
                    _ensure_within_base(self.parakeet_dir, self.parakeet_dir / f"{job_ref}.audio.b64")
                    if d.get("audio_b64")
                    else None
                )
                parakeet_targets.append((d, job_meta_path, job_audio_path))

            _atomic_write_bytes(spis_pdf_path, pdf_bytes)
            if paperless_pdf_path is not None:
                _atomic_write_bytes(paperless_pdf_path, pdf_bytes)

            # Ověření integrity trvale uložených PDF souborů po fsync ještě před potvrzením klientovi.
            if hashlib.sha256(spis_pdf_path.read_bytes()).hexdigest() != protocol_sha256:
                raise FieldPwaError(
                    500,
                    "CHYBA_ULOZENI_PDF",
                    f"Ověření SHA-256 trvale uloženého PDF '{spis_pdf_path.name}' selhalo.",
                )
            if paperless_pdf_path is not None and hashlib.sha256(paperless_pdf_path.read_bytes()).hexdigest() != protocol_sha256:
                raise FieldPwaError(
                    500,
                    "CHYBA_ULOZENI_PDF",
                    f"Ověření SHA-256 archivního PDF '{paperless_pdf_path.name}' selhalo.",
                )

            # Trvalé uložení originálních fotografií (binární obsah + kontrola SHA-256 na disku).
            persisted_photos: list[dict[str, Any]] = []
            for p_meta, p_bytes in zip(photos_res, photo_blobs):
                idx_num = int(p_meta["index"])
                raw_ext = Path(str(p_meta["filename"])).suffix.lower()
                safe_ext = raw_ext if raw_ext in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bin"} else ".bin"
                photo_file = _ensure_within_base(base_for_att, attachments_dir / f"foto-{idx_num:02d}{safe_ext}")
                _atomic_write_bytes(photo_file, p_bytes)
                if hashlib.sha256(photo_file.read_bytes()).hexdigest() != p_meta["sha256"]:
                    raise FieldPwaError(
                        500,
                        "CHYBA_ULOZENI_PRILOHY",
                        f"Ověření SHA-256 uložené fotografie #{idx_num} selhalo.",
                    )
                p_entry = {
                    **p_meta,
                    "attachment_id": f"foto-{idx_num:02d}",
                    "path": str(photo_file),
                }
                persisted_photos.append(p_entry)

            # Trvalé uložení originálního podpisu (SVG / PNG / tahy JSON + kontrola integrity).
            sig_svg_path_str = ""
            sig_png_path_str = ""
            if signature_raw.get("signature_svg"):
                sig_svg_file = _ensure_within_base(base_for_att, attachments_dir / "podpis.svg")
                _atomic_write_bytes(sig_svg_file, str(signature_raw["signature_svg"]).encode("utf-8"))
                sig_svg_path_str = str(sig_svg_file)
            if signature_raw.get("signature_png_bytes"):
                sig_png_file = _ensure_within_base(base_for_att, attachments_dir / "podpis.png")
                _atomic_write_bytes(sig_png_file, bytes(signature_raw["signature_png_bytes"]))
                sig_png_path_str = str(sig_png_file)
            sig_meta_file = _ensure_within_base(base_for_att, attachments_dir / "podpis.json")
            persisted_signature = {
                **signature_res,
                "svg_path": sig_svg_path_str,
                "png_path": sig_png_path_str,
                "meta_path": str(sig_meta_file),
                "strokes": signature_raw.get("strokes") or [],
            }
            _atomic_write_json(sig_meta_file, persisted_signature)

            full_record = {
                **protocol_doc,
                "photos": persisted_photos,
                "signature": persisted_signature,
                "protocol_sha256": protocol_sha256,
                "pdf_size_bytes": len(pdf_bytes),
                "paperless_doc_ref": paperless_doc_ref,
                "spis_pdf_path": str(spis_pdf_path),
                "paperless_pdf_path": str(paperless_pdf_path) if paperless_pdf_path is not None else "",
                "attachments_dir": str(attachments_dir),
                "persisted_photos": persisted_photos,
                "persisted_signature": persisted_signature,
            }
            _atomic_write_json(spis_meta_path, full_record)
            if paperless_meta_path is not None:
                _atomic_write_json(
                    paperless_meta_path,
                    {
                        "paperless_doc_ref": paperless_doc_ref,
                        "spis_id": spis_id,
                        "protocol_id": protocol_id,
                        "protocol_sha256": protocol_sha256,
                        "document_type": "terenni_protokol",
                        "status": "LOCKED",
                        "tags": ["polarita", "teren", dispatch_type, "immutable"],
                    },
                )

            spis_folder.mkdir(parents=True, exist_ok=True)
            stream_entry = json.dumps(
                {
                    "event": "FIELD_PROTOCOL_PRACTICE" if is_practice else "FIELD_PROTOCOL_LOCKED",
                    "spis_id": spis_id,
                    "protocol_id": protocol_id,
                    "protocol_sha256": protocol_sha256,
                    "paperless_doc_ref": paperless_doc_ref,
                    "technician_id": technician_id,
                    "is_practice": is_practice,
                    "locked_at": locked_at,
                    "kanal_r": KANAL_R_MODE,
                },
                ensure_ascii=False,
            )
            with spis_stream_path.open("a", encoding="utf-8") as fh:
                fh.write(stream_entry + "\n")
                fh.flush()
                os.fsync(fh.fileno())

            parakeet_queue_refs: list[str] = []
            for d, job_meta_path, job_audio_path in parakeet_targets:
                job_ref = d["dictation_id"]
                job_meta = {k: v for k, v in d.items() if k != "audio_b64"}
                _atomic_write_json(job_meta_path, job_meta)
                if job_audio_path is not None and d.get("audio_b64"):
                    _atomic_write_bytes(job_audio_path, d["audio_b64"].encode("ascii"))
                self._state["parakeet_jobs"][job_ref] = job_meta
                parakeet_queue_refs.append(job_ref)

            sync_result = {
                "status": "ok",
                "persisted": True,
                "protocol_status": "PRACTICE" if is_practice else "LOCKED",
                "is_practice": is_practice,
                "deduplicated": False,
                "client_sync_id": client_sync_id,
                "idempotency_key": idempotency_key,
                "payload_fingerprint": incoming_fp,
                "payload_section_hashes": incoming_sections,
                "amendment_of_protocol_id": amendment_of_protocol_id,
                "amendment_reason": amendment_reason,
                "has_defects": bool(checklist_res.get("has_defects") or top_defect_note),
                "defects_count": int(checklist_res.get("defects_count") or 0) + (
                    1
                    if top_defect_note and all(top_defect_note != d.get("note") for d in checklist_res.get("defects") or [])
                    else 0
                ),
                "spis_id": spis_id,
                "protocol_id": protocol_id,
                "dispatch_type": dispatch_type,
                "technician_id": technician_id,
                "locked_at": locked_at,
                "protocol_sha256": protocol_sha256,
                "pdf_size_bytes": len(pdf_bytes),
                "paperless_doc_ref": paperless_doc_ref,
                "spis_pdf_path": str(spis_pdf_path),
                "paperless_pdf_path": str(paperless_pdf_path) if paperless_pdf_path is not None else "",
                "attachments_dir": str(attachments_dir),
                "photos_count": len(persisted_photos),
                "photo_sha256s": [p["sha256"] for p in persisted_photos],
                "persisted_photos": persisted_photos,
                "signature_sha256": signature_res["signature_sha256"],
                "persisted_signature": persisted_signature,
                "parakeet_queue_refs": parakeet_queue_refs,
                "parakeet_zone": AIRGAP_ZONE,
                "kanal_r": KANAL_R_MODE,
                "meter_evidencni_cislo": meter_res["evidencni_cislo"],
                "meter_kalibrace_cislo": meter_res["kalibrace_cislo"],
            }

            self._state["sync_records"][idempotency_key] = sync_result
            if not is_practice:
                self._state["locked_protocols"][protocol_id] = {
                    "protocol_sha256": protocol_sha256,
                    "paperless_doc_ref": paperless_doc_ref,
                    "idempotency_key": idempotency_key,
                    "spis_id": spis_id,
                }
                self._state["spis_documents"][protocol_id] = str(spis_pdf_path)
                if paperless_pdf_path is not None:
                    self._state["paperless_documents"][paperless_doc_ref] = str(paperless_pdf_path)
            self._save_state()

            return dict(sync_result)

    def sync_offline_batch(
        self,
        batch_payload: Mapping[str, Any],
        *,
        server_today: date | str | None = None,
    ) -> dict[str, Any]:
        """Idempotentně synchronizuje jednu dávku nebo seznam položek (`items`) z offline fronty."""
        if not isinstance(batch_payload, Mapping):
            raise FieldPwaError(400, "NEPLATNA_DAVKA", "Synchronizační dávka musí být JSON objekt.")

        with self._lock:
            if "items" in batch_payload:
                items = batch_payload["items"]
                if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
                    raise FieldPwaError(400, "NEPLATNA_DAVKA", "Pole `items` musí být seznam.")
                results = [self._process_single_sync(item, server_today=server_today) for item in items]
                return {
                    "status": "ok",
                    "count": len(results),
                    "deduplicated_count": sum(1 for r in results if r["deduplicated"]),
                    "deduplicated": all(r["deduplicated"] for r in results) if results else False,
                    "results": results,
                    "spis_documents_count": self.count_spis_pdfs(),
                    "paperless_documents_count": self.count_paperless_pdfs(),
                }

            return self._process_single_sync(batch_payload, server_today=server_today)

    def count_spis_pdfs(self) -> int:
        return sum(1 for _ in self.spisy_dir.rglob("*.pdf"))

    def count_paperless_pdfs(self) -> int:
        return sum(1 for _ in self.paperless_dir.glob("*.pdf"))

    def count_parakeet_jobs(self) -> int:
        return sum(1 for _ in self.parakeet_dir.glob("*.json"))

    def close(self) -> None:
        if self._owned_tmp is not None:
            self._owned_tmp.cleanup()
            self._owned_tmp = None


# --- HTTP server pro lokální i testovací obsluhu PWA ------------------------------------------

def create_pwa_http_server(
    engine: FieldPwaEngine,
    host: str = "127.0.0.1",
    port: int = 0,
) -> ThreadingHTTPServer:
    """Vytvoří HTTP server obsluhující `/teren`, `/teren/manifest.webmanifest`, `/teren/sw.js` a `/api/teren/*`."""
    bundle = build_pwa_bundle()

    class FieldPwaHttpHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(
            self,
            status_code: int,
            body: bytes,
            content_type: str,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store" if content_type.startswith("application/json") else "public, max-age=60")
            if extra_headers:
                for k, v in extra_headers.items():
                    self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _send_json(self, status_code: int, payload: Any) -> None:
            data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._send_bytes(status_code, data, "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path in ("/teren", "/teren/"):
                self._send_bytes(200, bundle["teren.html"].encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/teren/offline":
                self._send_bytes(200, bundle["offline.html"].encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/teren/manifest.webmanifest":
                self._send_bytes(
                    200,
                    bundle["manifest.webmanifest"].encode("utf-8"),
                    "application/manifest+json; charset=utf-8",
                )
                return
            if path == "/teren/sw.js":
                self._send_bytes(
                    200,
                    bundle["sw.js"].encode("utf-8"),
                    "application/javascript; charset=utf-8",
                    extra_headers={"Service-Worker-Allowed": "/teren"},
                )
                return
            if path == "/api/teren/health":
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "version": VERSION,
                        "pwa_idb_name": PWA_IDB_NAME,
                        "kanal_r": KANAL_R_MODE,
                        "spis_documents_count": engine.count_spis_pdfs(),
                        "paperless_documents_count": engine.count_paperless_pdfs(),
                    },
                )
                return
            if path == "/api/teren/vyjezdy":
                qs = parse_qs(parsed.query)
                tech = (
                    self.headers.get("X-Polarita-Employee-Id")
                    or (qs.get("technician_id") or [""])[0]
                    or "3403"
                ).strip()
                target_day = (qs.get("date") or [None])[0]
                try:
                    result = engine.download_daily_dispatches(tech, target_date=target_day)
                    self._send_json(200, result)
                except FieldPwaError as exc:
                    self._send_json(exc.status_code, exc.to_dict())
                return

            self._send_json(404, {"error_code": "NOT_FOUND", "message": f"Neznámá cesta: {path}"})

        def do_POST(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/api/teren/sync":
                self._send_json(404, {"error_code": "NOT_FOUND", "message": f"Neznámá cesta: {parsed.path}"})
                return

            raw_cl = self.headers.get("Content-Length")
            try:
                if raw_cl is None or not raw_cl.strip():
                    raise ValueError("Chybí hlavička Content-Length.")
                length = int(raw_cl)
                if length < 0:
                    raise ValueError("Content-Length nesmí být záporný.")
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error_code": "NEPLATNA_DELKA", "message": f"Neplatný Content-Length: {exc}"})
                return

            if length > MAX_POST_BODY_BYTES:
                self._send_json(
                    413,
                    {
                        "error_code": "PAYLOAD_PRILIS_VELKY",
                        "message": f"Tělo požadavku ({length} B) překračuje limit {MAX_POST_BODY_BYTES} B.",
                    },
                )
                return

            try:
                raw_body = self.rfile.read(length)
                payload = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
                self._send_json(400, {"error_code": "NEPLATNY_JSON", "message": f"Neplatný JSON vstup: {exc}"})
                return

            try:
                result = engine.sync_offline_batch(payload)
                self._send_json(200, result)
            except FieldPwaError as exc:
                self._send_json(exc.status_code, exc.to_dict())
            except (ValueError, TypeError) as exc:
                self._send_json(400, {"error_code": "NEPLATNY_VSTUP", "message": f"Neplatná struktura vstupu: {exc}"})

    return ThreadingHTTPServer((host, port), FieldPwaHttpHandler)


# --- Demo offline-sync simulace ---------------------------------------------------------------

def _synthetic_png_b64(tag: str) -> str:
    """Vytvoří malou deterministickou binární reprezentaci fotky/podpisu pro offline demo."""
    raw = b"\x89PNG\r\n\x1a\nPOLARITA-TEREN-" + tag.encode("utf-8") + b"-IMG-DATA"
    return base64.b64encode(raw).decode("ascii")


def run_demo_offline_sync(storage_dir: Path | str | None = None) -> dict[str, Any]:
    """Nasimuluje kompletní terénní výjezd v režimu Letadlo + 2x synchronizaci pro důkaz 0 duplicit."""
    today_iso = _prague_today().isoformat()
    valid_until = (_prague_today().replace(year=_prague_today().year + 1)).isoformat()
    expired_date = (_prague_today().replace(year=_prague_today().year - 1)).isoformat()

    engine = FieldPwaEngine(
        storage_dir=storage_dir,
        meters_catalog={
            "MER-E2A-001": {
                "evidencni_cislo": "MER-E2A-001",
                "nazev": "Metrel EurotestXD MI 3155",
                "vyrobni_cislo": "MI3155-2026-001",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": valid_until,
                "paperless_doc_id": 42,
                "paperless_url": "/archiv/documents/42/download/",
            },
            "MER-E2A-EXP": {
                "evidencni_cislo": "MER-E2A-EXP",
                "nazev": "Záložní měřič smyčky (expirovaný)",
                "vyrobni_cislo": "EXP-2024-099",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2024-0099",
                "kalibrace_platna_do": expired_date,
                "paperless_doc_id": 19,
                "paperless_url": "/archiv/documents/19/download/",
            },
        },
        dispatches_catalog={
            "POL-2026-00413": {
                "spis_id": "POL-2026-00413",
                "dispatch_type": "revize_ez",
                "technician_id": "3403",
                "scheduled_date": today_iso,
                "object_name": "SVJ Sluneční 14 — hlavní rozvodna v suterénu",
                "meter_code": "MER-E2A-001",
            }
        },
    )

    morning_pack = engine.download_daily_dispatches("3403", target_date=today_iso)
    bundle = build_pwa_bundle()

    # Práce v režimu Letadlo (bez signálu v suterénu): kompletní checklist, 5 fotek, podpis, offline diktát.
    photos = []
    for idx in range(1, 6):
        b64 = _synthetic_png_b64(f"POL-2026-00413-photo-{idx}")
        sha = hashlib.sha256(base64.b64decode(b64)).hexdigest()
        photos.append(
            {
                "filename": f"rozvadec-suteren-{idx:02d}.jpg",
                "captured_at": f"{today_iso}T09:{10 + idx:02d}:00+01:00",
                "gps": {
                    "lat": round(50.075500 + idx * 0.000012, 6),
                    "lon": round(14.437800 + idx * 0.000015, 6),
                    "accuracy_m": 6.5,
                },
                "sha256": sha,
                "content_b64": b64,
            }
        )

    batch_payload = {
        "client_sync_id": "sync-offline-POL-2026-00413-001",
        "idempotency_key": "sync-offline-POL-2026-00413-001",
        "spis_id": "POL-2026-00413",
        "protocol_id": "PROT-POL-2026-00413",
        "dispatch_type": "revize_ez",
        "technician_id": "3403",
        "locked_at": f"{today_iso}T09:42:00+01:00",
        "meter": {"evidencni_cislo": "MER-E2A-001"},
        "checklist": {
            "vizualni_prohlidka": True,
            "izolacni_odpor": True,
            "impedance_smycky": True,
            "proudove_chranice": True,
            "pospojeni_uzemneni": True,
            "poznamka_zavady": "Výměna popisků okruhů 1 až 12 provedena.",
        },
        "photos": photos,
        "signature": {
            "signer_name": "Lukáš Král",
            "signed_at": f"{today_iso}T09:40:00+01:00",
            "signature_svg": '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 90"><path d="M12 60 L90 25 L165 58 L240 20" fill="none" stroke="#0f172a" stroke-width="3"/></svg>',
            "signature_png_b64": _synthetic_png_b64("signature-3403"),
        },
        "voice_dictations": [
            {
                "dictation_id": "dict-POL-2026-00413-01",
                "mode": "offline_parakeet_queue",
                "kanal_r": KANAL_R_MODE,
                "text_preview": "Hlavní rozváděč v suterénu bez zjištěných závad, izolační odpory vyhovují.",
                "audio_b64": _synthetic_png_b64("audio-note-01"),
            }
        ],
    }

    # Obnova signálu: 2x synchronizace stejné dávky pro ověření idempotence a 0 duplicit.
    first_sync = engine.sync_offline_batch(batch_payload)
    second_sync = engine.sync_offline_batch(batch_payload)

    pdf_path = Path(first_sync["spis_pdf_path"])
    pdf_header_valid = pdf_path.read_bytes().startswith(b"%PDF-1.4")

    return {
        "module": "M-13",
        "release": RELEASE_TAG,
        "airplane_mode_simulated": True,
        "pwa_bundle": {
            "idb_name": PWA_IDB_NAME,
            "cache_name": PWA_CACHE_NAME,
            "manifest_start_url": build_manifest()["start_url"],
            "sw_has_cache_first": "caches.match(req)" in bundle["sw.js"],
            "html_has_indexeddb": PWA_IDB_NAME in bundle["teren.html"],
        },
        "morning_download_count": len(morning_pack["dispatches"]),
        "first_sync": first_sync,
        "second_sync": second_sync,
        "idempotency_verified": (
            first_sync["deduplicated"] is False
            and second_sync["deduplicated"] is True
            and first_sync["protocol_sha256"] == second_sync["protocol_sha256"]
            and first_sync["paperless_doc_ref"] == second_sync["paperless_doc_ref"]
        ),
        "zero_duplicates_verified": (
            engine.count_spis_pdfs() == 1
            and engine.count_paperless_pdfs() == 1
            and engine.count_parakeet_jobs() == 1
        ),
        "pdf_v14_valid": pdf_header_valid,
        "kanal_r": KANAL_R_MODE,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="M-13 Offline-first terénní PWA a synchronizační jádro pro Polarita s.r.o."
    )
    parser.add_argument(
        "--demo-offline-sync",
        action="store_true",
        help="Spustí end-to-end simulaci terénního výjezdu v režimu Letadlo a 2x idempotentní synchronizaci.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Vypíše výsledek ve strukturovaném JSON formátu.",
    )
    parser.add_argument(
        "--storage-dir",
        type=Path,
        default=None,
        help="Volitelná cesta k pracovnímu úložišti (/spisy, Paperless-ngx fronta, Parakeet fronta).",
    )
    parser.add_argument(
        "--export-pwa",
        type=Path,
        default=None,
        help="Vyexportuje statický PWA balíček (manifest.webmanifest, sw.js, teren.html, offline.html) do adresáře.",
    )
    parser.add_argument(
        "--serve",
        action="store_true",
        help="Spustí lokální HTTP server pro PWA /teren a API /api/teren/*.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="HTTP bind host (výchozí 127.0.0.1).")
    parser.add_argument("--port", type=int, default=18213, help="HTTP port (výchozí 18213).")
    args = parser.parse_args(argv)

    if args.export_pwa is not None:
        out_dir: Path = args.export_pwa
        out_dir.mkdir(parents=True, exist_ok=True)
        bundle = build_pwa_bundle()
        for filename, content in bundle.items():
            _atomic_write_bytes(out_dir / filename, content.encode("utf-8"))
        summary = {"status": "ok", "exported_to": str(out_dir), "files": sorted(bundle.keys())}
        if args.json:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        else:
            print(f"[M-13] PWA balíček vyexportován do {out_dir}")
        return 0

    if args.demo_offline_sync:
        report = run_demo_offline_sync(storage_dir=args.storage_dir)
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(
                f"[M-13] Demo offline sync OK: sha256={report['first_sync']['protocol_sha256']} "
                f"dedup={report['second_sync']['deduplicated']}"
            )
        return 0

    if args.serve:
        engine = FieldPwaEngine(storage_dir=args.storage_dir)
        server = create_pwa_http_server(engine, host=args.host, port=args.port)
        actual_port = server.server_address[1]
        print(f"[M-13] Terénní PWA běží na http://{args.host}:{actual_port}/teren", file=sys.stderr)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            server.shutdown()
        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

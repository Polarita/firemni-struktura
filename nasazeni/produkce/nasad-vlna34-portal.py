#!/usr/bin/env python3
"""Idempotentní nasazení PostgreSQL schématu (`polarita_vlna34`) a živého
webového routeru modulů Vlny 3 a Vlny 4 (`polarita_vlna34_portal.py`)
do Kokpitu (`polarita-muj-profil.py` + `polarita-muj-profil.service`).

Spouští se na `polarita-hq` jako root:
  python3 nasad-vlna34-portal.py
"""

from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import sys
from urllib.request import urlopen

HERE = Path(__file__).resolve().parent
PORTAL_DIR = Path("/usr/local/lib/polarita-portal")
PROFIL_PY = PORTAL_DIR / "polarita-muj-profil.py"
SCHEMA_SQL = HERE / "vlna34_schema.sql"
PG_VM = "postgres-test"
PG_DB = "db_erp_lhutnik"
HEALTH_URL = "http://127.0.0.1:18203/health"

VLNA34_MODULES: tuple[str, ...] = (
    "polarita_vlna34_portal.py",
    "polarita_terenni_pwa.py",
    "polarita_van_wms.py",
    "polarita_dilensky_terminal.py",
    "polarita_svj_portal.py",
    "polarita_jednoklik_nabidky.py",
    "polarita_verejny_asistent.py",
    "polarita_ocr_faktur.py",
    "polarita_cashflow_osy.py",
    "polarita_bom_rozvadece.py",
    "polarita_skoleni_scriberr.py",
    "polarita_manual_builder_s6.py",
)

_IMPORT_MARKER = "import polarita_vlna34_portal"
_GET_MARKER = "if polarita_vlna34_portal.handles_get(path):"
_POST_MARKER = "if polarita_vlna34_portal.handles_post(path):"
_CARDS_MARKER = "polarita_vlna34_portal.render_kokpit_vlna34_cards(prefix=prefix)"


def apply_vlna34_schema(schema_path: Path = SCHEMA_SQL, *, vm: str = PG_VM, db: str = PG_DB) -> None:
    """Idempotentně aplikuje DDL + seedovací data `vlna34_schema.sql` do `db_erp_lhutnik`."""
    sql = schema_path.read_text(encoding="utf-8")
    cmd = [
        "incus",
        "exec",
        "-T",
        vm,
        "--",
        "runuser",
        "-u",
        "postgres",
        "--",
        "psql",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        db,
    ]
    done = subprocess.run(cmd, input=sql, text=True, capture_output=True, timeout=60)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise RuntimeError(f"Aplikace {schema_path.name} do {vm}/{db} selhala: {detail}")


def patch_muj_profil_py(src: str) -> str:
    """Čistě a idempotentně napojí `polarita_vlna34_portal` do `polarita-muj-profil.py`."""
    out = src

    # 1. Import polarita_vlna34_portal
    if _IMPORT_MARKER not in out:
        import_block = (
            "import sys as _sys_vlna34\n"
            'if "/usr/local/lib/polarita-portal" not in _sys_vlna34.path:\n'
            '    _sys_vlna34.path.insert(0, "/usr/local/lib/polarita-portal")\n'
            "import polarita_vlna34_portal  # noqa: E402\n"
        )
        if "import kokpit_hlas" in out:
            anchor = "import kokpit_hlas"
            line_end = out.find("\n", out.index(anchor))
            pos = len(out) if line_end == -1 else line_end + 1
            out = out[:pos] + import_block + out[pos:]
        elif 'CMDK_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-cmdk.js")' in out:
            anchor = 'CMDK_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-cmdk.js")'
            out = out.replace(anchor, anchor + "\n" + import_block.rstrip("\n"), 1)
        elif "class ProfilHandler(BaseHTTPRequestHandler):" in out:
            anchor = "class ProfilHandler(BaseHTTPRequestHandler):"
            out = out.replace(anchor, import_block + "\n" + anchor, 1)
        else:
            raise RuntimeError("V polarita-muj-profil.py nebyl nalezen anchor pro import polarita_vlna34_portal.")

    # 2. Dispatch v do_GET před `if path == "/api/kpi":`
    if _GET_MARKER not in out:
        get_block = '''        if polarita_vlna34_portal.handles_get(path):
            try:
                try:
                    profile = self.current_profile()
                except PermissionError:
                    if path in ("/jednoklik/potvrdit", "/teren/offline", "/teren/manifest.webmanifest", "/teren/sw.js"):
                        profile = {"uid": "public", "email": "", "full_name": "Veřejný přístup", "employee_id": "", "offices": [], "groups": [], "is_executive": False, "is_partner": False}
                    else:
                        raise
                query = parse_qs(parsed.query)
                st, ct, body_bytes = polarita_vlna34_portal.dispatch_get(path, query, profile, prefix=prefix)
                self.send_response(st)
                self.send_header("Content-Type", ct)
                for hk, hv in polarita_vlna34_portal.response_headers(path, ct).items():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba modulu Vlny 3+4</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

'''
        if '        if path == "/api/kpi":' in out:
            out = out.replace('        if path == "/api/kpi":', get_block + '        if path == "/api/kpi":', 1)
        elif '        if path == "/dohled":' in out:
            out = out.replace('        if path == "/dohled":', get_block + '        if path == "/dohled":', 1)
        else:
            raise RuntimeError('V polarita-muj-profil.py nebyla nalezena kotva `if path == "/api/kpi":` v do_GET.')

    # 3. Dispatch v do_POST před `if path in ("/api/hlas/token", "/api/hlas/tool"):`
    if _POST_MARKER not in out:
        post_block = '''        if polarita_vlna34_portal.handles_post(path):
            try:
                clen = int(self.headers.get("Content-Length") or "0")
                raw_bytes = self.rfile.read(min(max(clen, 0), 2 * 1024 * 1024)) if clen > 0 else b""
                req_ct = self.headers.get("Content-Type") or "application/x-www-form-urlencoded"
                client_ip = (self.headers.get("X-Forwarded-For") or (self.client_address[0] if self.client_address else "127.0.0.1")).split(",")[0].strip()
                st, ct, body_bytes = polarita_vlna34_portal.dispatch_post(
                    path, raw_bytes, req_ct, profile, prefix=prefix, client_ip=client_ip
                )
                self.send_response(st)
                self.send_header("Content-Type", ct)
                for hk, hv in polarita_vlna34_portal.response_headers(path, ct).items():
                    self.send_header(hk, hv)
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba modulu Vlny 3+4</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

'''
        hlas_anchor = '        if path in ("/api/hlas/token", "/api/hlas/tool"):'
        fallback_post_anchor = '        clen = int(self.headers.get("Content-Length") or "0")\n        raw_body = self.rfile.read(min(clen, 16384)).decode("utf-8", errors="replace")'
        if hlas_anchor in out:
            out = out.replace(hlas_anchor, post_block + hlas_anchor, 1)
        elif fallback_post_anchor in out:
            out = out.replace(fallback_post_anchor, post_block + fallback_post_anchor, 1)
        else:
            raise RuntimeError('V polarita-muj-profil.py nebyla nalezena kotva `/api/hlas/token` v do_POST.')

    # 4. Karty v Kokpitu před sekcí `Obchodní a provozní KPI`
    if _CARDS_MARKER not in out:
        kpi_assign = "        business_kpi_html = (\n"
        cards_snippet = "        {polarita_vlna34_portal.render_kokpit_vlna34_cards(prefix=prefix)}\n"
        if kpi_assign in out:
            out = out.replace(
                kpi_assign,
                "        business_kpi_html = polarita_vlna34_portal.render_kokpit_vlna34_cards(prefix=prefix) + (\n",
                1,
            )
        elif "Obchodní a provozní KPI" in out:
            kpi_idx = out.find("Obchodní a provozní KPI")
            card_idx = out.rfind('<div class="card', 0, kpi_idx)
            if card_idx != -1 and (kpi_idx - card_idx) < 600:
                line_start = out.rfind("\n", 0, card_idx)
                insert_pos = 0 if line_start == -1 else line_start + 1
                out = out[:insert_pos] + cards_snippet + out[insert_pos:]
            else:
                line_start = out.rfind("\n", 0, kpi_idx)
                insert_pos = 0 if line_start == -1 else line_start + 1
                out = out[:insert_pos] + cards_snippet + out[insert_pos:]
        elif '        <div class="card" style="border-color:#93c5fd">' in out:
            anchor = '        <div class="card" style="border-color:#93c5fd">'
            out = out.replace(anchor, cards_snippet + anchor, 1)
        else:
            raise RuntimeError("V polarita-muj-profil.py nebyla nalezena kotva `Obchodní a provozní KPI`.")

    return out


def sync_portal_modules(target_dir: Path = PORTAL_DIR) -> list[Path]:
    """Zkopíruje `polarita_vlna34_portal.py` a moduly Vlny 3+4 do `/usr/local/lib/polarita-portal`."""
    target_dir.mkdir(parents=True, exist_ok=True)
    copied: list[Path] = []
    for fname in VLNA34_MODULES:
        src = HERE / fname
        if src.is_file():
            dst = target_dir / fname
            if src.resolve() != dst.resolve():
                shutil.copy2(src, dst)
            copied.append(dst)
    return copied


def verify_health(url: str = HEALTH_URL) -> str:
    """Ověří lokální endpoint `/health` po restartu `polarita-muj-profil.service`."""
    import time
    last_err: Exception | None = None
    for _ in range(10):
        try:
            with urlopen(url, timeout=10) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"Endpoint {url} vrátil HTTP {resp.status}.")
                return resp.read().decode("utf-8", errors="replace")
        except Exception as exc:
            last_err = exc
            time.sleep(0.6)
    raise RuntimeError(f"Endpoint {url} neodpověděl po restartu: {last_err}")


def main() -> int:
    apply_vlna34_schema()
    print("[Vlna34] Schéma polarita_vlna34 aplikováno do db_erp_lhutnik")

    copied = sync_portal_modules()
    print(f"[Vlna34] Zkopírováno {len(copied)} modulů do {PORTAL_DIR}")

    src = PROFIL_PY.read_text(encoding="utf-8")
    patched = patch_muj_profil_py(src)
    if patched != src:
        PROFIL_PY.write_text(patched, encoding="utf-8")
        print("[Vlna34] polarita-muj-profil.py aktualizován")
    else:
        print("[Vlna34] polarita-muj-profil.py už obsahuje routy Vlny 3+4")

    subprocess.run([sys.executable, "-m", "py_compile", str(PROFIL_PY)], check=True)
    subprocess.run(
        [sys.executable, "-m", "py_compile", str(PORTAL_DIR / "polarita_vlna34_portal.py")],
        check=True,
    )
    subprocess.run(["systemctl", "restart", "polarita-muj-profil.service"], check=True)
    subprocess.run(["systemctl", "is-active", "--quiet", "polarita-muj-profil.service"], check=True)
    health_body = verify_health()
    print(f"[Vlna34] polarita-muj-profil.service aktivní · /health: {health_body}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

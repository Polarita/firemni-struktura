#!/usr/bin/env python3
"""Idempotentní napojení hlasové ai sekretářky (3602/3101) a Proactive Video (krok M-05)
do Kokpitu (`polarita-muj-profil.py` + `polarita-muj-profil.service`).

Spouští se na `polarita-hq` jako root:
  python3 nasad-kokpit-hlas.py
"""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

PROFIL_PY = Path("/usr/local/lib/polarita-portal/polarita-muj-profil.py")
SERVICE_FILE = Path("/etc/systemd/system/polarita-muj-profil.service")
GEMINI_CRED = Path("/etc/polarita/muj-profil/gemini-api-key.cred")


def patch_muj_profil_py(src: str) -> str:
    out = src

    # 1. Import kokpit_hlas a cesty k JS souborům
    if "HLAS_JS_FILE" not in out:
        anchor = 'CMDK_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-cmdk.js")'
        if anchor not in out:
            raise RuntimeError("V polarita-muj-profil.py nebyl nalezen anchor CMDK_JS_FILE.")
        addition = (
            anchor
            + '\nHLAS_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-hlas.js")\n'
            + 'HLAS_WORKLET_FILE = Path("/usr/local/lib/polarita-portal/kokpit-hlas-worklet.js")\n'
            + "import sys as _sys\n"
            + 'if "/usr/local/lib/polarita-portal" not in _sys.path:\n'
            + '    _sys.path.insert(0, "/usr/local/lib/polarita-portal")\n'
            + "import kokpit_hlas  # noqa: E402"
        )
        out = out.replace(anchor, addition, 1)

    # 2. Vložení skriptu kokpit-hlas.js do HTML Kokpitu + oprava skrytí #cmdk-overlay (display:none místo display:flex)
    out = out.replace(
        'hidden style="position:fixed;inset:0;background:rgba(15,23,42,.55);z-index:9999;display:flex;align-items:flex-start;justify-content:center;padding-top:10vh"',
        'hidden style="position:fixed;inset:0;background:rgba(15,23,42,.55);z-index:9999;display:none;align-items:flex-start;justify-content:center;padding-top:10vh"',
    )
    if 'src="{p}/kokpit-hlas.js"' not in out:
        script_anchor = '<script src="{p}/kokpit-cmdk.js" defer></script>'
        if script_anchor not in out:
            raise RuntimeError("V polarita-muj-profil.py nebyl nalezen tag kokpit-cmdk.js.")
        script_add = (
            script_anchor
            + '\n  <script src="{p}/kokpit-hlas.js" data-api-base="{p}/api/hlas" data-worklet-url="{p}/kokpit-hlas-worklet.js" defer></script>'
        )
        out = out.replace(script_anchor, script_add, 1)

    # 3. CSP pro AudioWorklet (blob:) + Gemini Live Constrained WebSocket + Proactive Video
    old_csp = (
        'self.send_header("Content-Security-Policy", '
        '"default-src \'self\'; style-src \'unsafe-inline\'; img-src \'self\' data:; frame-ancestors \'none\'")'
    )
    new_csp = (
        'self.send_header("Content-Security-Policy", '
        '"default-src \'self\'; style-src \'unsafe-inline\'; img-src \'self\' data: blob:; '
        "connect-src 'self' wss://generativelanguage.googleapis.com; "
        "media-src 'self' blob:; worker-src 'self' blob:; frame-ancestors 'none'\")"
    )
    if old_csp in out:
        out = out.replace(old_csp, new_csp, 1)

    # 4. GET /kokpit-hlas.js a /kokpit-hlas-worklet.js
    if 'if path in ("/kokpit-hlas.js", "/kokpit-hlas-worklet.js"):' not in out:
        get_anchor = '        if path == "/kokpit-cmdk.js":'
        if get_anchor not in out:
            raise RuntimeError("V polarita-muj-profil.py nebyla nalezena routa /kokpit-cmdk.js.")
        get_block = '''        if path in ("/kokpit-hlas.js", "/kokpit-hlas-worklet.js"):
            try:
                self.current_profile()
                js_path = HLAS_JS_FILE if path == "/kokpit-hlas.js" else HLAS_WORKLET_FILE
                raw = js_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=500)
            return

'''
        out = out.replace(get_anchor, get_block + get_anchor, 1)

    # 5. POST /api/hlas/token a /api/hlas/tool
    if 'if path in ("/api/hlas/token", "/api/hlas/tool"):' not in out:
        post_anchor = '        clen = int(self.headers.get("Content-Length") or "0")\n        raw_body = self.rfile.read(min(clen, 16384)).decode("utf-8", errors="replace")'
        if post_anchor not in out:
            raise RuntimeError("V polarita-muj-profil.py nebyl nalezen anchor v do_POST.")
        post_block = '''        if path in ("/api/hlas/token", "/api/hlas/tool"):
            try:
                clen = int(self.headers.get("Content-Length") or "0")
                raw_json = self.rfile.read(min(max(clen, 0), 65536)).decode("utf-8", errors="replace")
                body = json.loads(raw_json) if raw_json.strip() else {}
                if not isinstance(body, dict):
                    self.send_json({"ok": False, "error": "Očekáván JSON objekt."}, status=400)
                    return
                user_ctx = {
                    "offices": list(profile.get("offices") or []),
                    "is_exec": bool(profile.get("is_executive")),
                    "user_name": str(profile.get("full_name") or profile.get("email") or ""),
                    "employee_id": str(profile.get("employee_id") or ""),
                }
                persona = str(body.get("persona") or "3602").strip()
                if path == "/api/hlas/token":
                    res = kokpit_hlas.mint_ephemeral_token(persona, user_ctx)
                    self.send_json(res, status=200 if res.get("ok") else 403)
                else:
                    tool_name = str(body.get("name") or "").strip()
                    tool_args = body.get("args") or {}
                    res = kokpit_hlas.execute_voice_tool(persona, tool_name, tool_args, user_ctx)
                    status_code = 200 if res.get("ok") else (403 if res.get("code") in ("FORBIDDEN", "KANAL_R_FORBIDDEN") else 400)
                    self.send_json(res, status=status_code)
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc), "code": "FORBIDDEN"}, status=403)
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc), "code": "ERROR"}, status=502)
            return

'''
        out = out.replace(post_anchor, post_block + post_anchor, 1)

    return out


def patch_service_unit(src: str) -> str:
    cred_line = f"LoadCredentialEncrypted=gemini-api-key:{GEMINI_CRED}"
    if cred_line in src or not GEMINI_CRED.is_file():
        return src
    anchor = "LoadCredentialEncrypted=polarita-iam-sprava:/etc/polarita/iam-proxy/polarita-iam-sprava.cred"
    if anchor in src:
        return src.replace(anchor, anchor + "\n" + cred_line, 1)
    return src


def main() -> int:
    src = PROFIL_PY.read_text(encoding="utf-8")
    patched = patch_muj_profil_py(src)
    if patched != src:
        PROFIL_PY.write_text(patched, encoding="utf-8")
        print("[M-05] polarita-muj-profil.py aktualizován")
    else:
        print("[M-05] polarita-muj-profil.py už má hlasové routy")

    if SERVICE_FILE.is_file():
        svc_src = SERVICE_FILE.read_text(encoding="utf-8")
        svc_new = patch_service_unit(svc_src)
        if svc_new != svc_src:
            SERVICE_FILE.write_text(svc_new, encoding="utf-8")
            print("[M-05] polarita-muj-profil.service aktualizována o gemini-api-key.cred")

    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "restart", "polarita-muj-profil.service"], check=True)
    subprocess.run(["systemctl", "is-active", "--quiet", "polarita-muj-profil.service"], check=True)
    print("[M-05] polarita-muj-profil.service aktivní")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

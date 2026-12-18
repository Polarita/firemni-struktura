"""Odesílá čas skutečného vyhodnocení služby z jádra Checkmk na lokální záložní uzel a do portálu."""
import json
import socket
import subprocess
import time


def build_portal_payload(live, *, now_ts, livestatus_ok, error_msg=None):
    """Sestaví JSON pro portál vždy včetně metadat o výsledku dotazu do Livestatus."""
    payload = {}
    if isinstance(live, dict):
        for key, value in live.items():
            if key != "_meta" and isinstance(value, dict):
                payload[key] = value
    payload["_meta"] = {
        "zapsano": int(now_ts),
        "livestatus_ok": bool(livestatus_ok),
        "chyba": str(error_msg) if error_msg else None,
    }
    return payload


def dispatch_status(runner=subprocess.run, now_ts=None):
    now = int(time.time() if now_ts is None else now_ts)
    live = None
    cmk = 0
    livestatus_ok = False
    error_msg = None
    try:
        result = runner(
            [
                "incus", "exec", "-T", "checkmk-test", "--", "runuser", "-u", "polarita", "--",
                "python3", "/usr/local/lib/polarita-dohled/livestatus.py",
            ],
            capture_output=True,
            timeout=15,
        )
        if result.returncode == 0:
            parsed = json.loads(result.stdout)
            if isinstance(parsed, dict):
                live = parsed
                cmk = int(live.get("Polarita aktualnost sond", {}).get("cas", 0) or 0)
                livestatus_ok = bool(cmk)
                if not livestatus_ok:
                    error_msg = "Chybí čas vyhodnocení služby Polarita aktualnost sond"
            else:
                error_msg = "Neplatný výstup Livestatus (očekáván JSON objekt)"
        else:
            error_msg = f"Livestatus skončil s kódem {result.returncode}"
    except Exception as exc:
        error_msg = f"Dotaz na Livestatus selhal ({type(exc).__name__})"

    runner(
        [
            "incus", "exec", "-T", "restic-test", "--", "runuser", "-u", "pol-watchdog", "--",
            "python3", "/usr/local/lib/polarita-watchdog/watchdog.py", "--prijem",
        ],
        input=json.dumps({"polarita-hq": now, "checkmk": cmk}).encode(),
        check=True,
        timeout=15,
    )

    # Portál musí dostat aktuální záznam i při selhání Livestatus nebo zamrznutí Check_MK,
    # aby nikdy nezobrazoval zastaralá data bez varování.
    payload = build_portal_payload(live, now_ts=now, livestatus_ok=livestatus_ok, error_msg=error_msg)
    runner(
        [
            "incus", "exec", "-T", "reditelstvi-test", "--", "sh", "-ec",
            'cd /usr/local/share; t=$(mktemp .dohled-XXXXXXXX); cat >"$t"; chmod 0644 "$t"; mv -f "$t" polarita-dohled.json',
        ],
        input=json.dumps(payload, ensure_ascii=False).encode(),
        check=True,
        timeout=10,
    )
    return payload


if __name__ == "__main__":
    if socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Signál je určen pro firemní VM")
    dispatch_status()

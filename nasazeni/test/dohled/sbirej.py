"""Čtecí sondy ve firemní VM. Do Checkmk putují výhradně stavy a číselné metriky."""
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import smtplib
import socket
import ssl
import subprocess
import time
import urllib.error
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

LOCAL_LAST_OK_CACHE = Path("/run/polarita-dohled-posledni-uspech.json")


def run(*args,timeout=10):
    return subprocess.run(args,check=True,capture_output=True,text=True,stdin=subprocess.DEVNULL,timeout=timeout).stdout.strip()


def inside(name,*args,timeout=10):
    return run("incus","exec","-T",name,"--",*args,timeout=timeout)


def state(ok,summary,metrics="-"):
    return (0 if ok else 2,metrics,summary)


def pool():
    data = run("zpool","list","-Hp","-o","health,capacity","polarita_zfs").split()
    capacity = int(data[1].rstrip("%"))
    return state(data[0]=="ONLINE" and capacity<90,f"{data[0]}, využito {capacity} %",f"used={capacity}%;80;90")


def memory():
    info = dict((line.split(":")[0],int(line.split()[1])) for line in Path("/proc/meminfo").read_text().splitlines())
    available = info["MemAvailable"]//1024
    return state(available>=120,f"Dostupných {available} MiB",f"available={available}MiB")


def cpu():
    avg = os.getloadavg()[0]
    cores = len(os.sched_getaffinity(0))
    return (1 if avg>cores*3 else 0,f"load1={avg:.2f}",f"Minutová zátěž {avg:.2f} na {cores} CPU")


def instances():
    rows = list(csv.reader(run("incus","list","--format","csv","-c","ns").splitlines()))
    expected = {"caddy-test","headscale-test","stalwart-mx-test","openbao-test","vaultwarden-test",
                "postgres-test","valkey-test","garage-test","gitea-test","gitea-runner-test",
                "reditelstvi-test","keycloak-test","pecet-test","clamav-signatury-test","restic-test","checkmk-test",
                "zulip-test","zulip-fronta-test","paperclip-test"}
    missing = expected-set(name for name,status in rows if status=="RUNNING")
    if "karantena-test" not in dict(rows):
        missing.add("karantena-test")
    run("systemctl","is-active","--quiet","polarita-karantena.path","polarita-karantena.timer")
    return state(not missing,("Nedostupné "+", ".join(sorted(missing))) if missing else f"Běží {len(expected)} trvalých instancí a příjem fronty karantény",f"running={sum(s=='RUNNING' for _,s in rows)}")


def interfaces():
    links = [p for p in Path("/sys/class/net").glob("*") if p.name in {"enp5s0","eth0","app_internal","data_vault","dmz_edge"}]
    active = [p.name for p in links if (p/"operstate").read_text().strip()=="up"]
    required = {"app_internal","dmz_edge","data_vault"}
    return state(required.issubset(active),"Aktivní "+", ".join(sorted(active)))


def bao():
    ctx=ssl.create_default_context(cafile="/srv/polarita/infra/openbao-test/ca.crt")
    http=build_opener(ProxyHandler({}),HTTPSHandler(context=ctx))
    with http.open("https://10.239.33.10:8200/v1/sys/seal-status",timeout=5) as res:
        data=json.load(res)
    return state(data["initialized"] and not data["sealed"],f"Inicializován {data['initialized']}, uzamčen {data['sealed']}")


def proxy():
    ctx=ssl.create_default_context(cafile="/srv/polarita/infra/hrana/headscale-test-ca.crt")
    with socket.create_connection(("10.239.31.10",8443),timeout=5) as raw, ctx.wrap_socket(raw,server_hostname="vpn.polarita.test") as tls:
        remain=ssl.cert_time_to_seconds(tls.getpeercert()["notAfter"])-time.time()
    hours=remain/3600
    return state(hours>1,f"TLS pro vpn.polarita.test zbývá {hours:.1f} h",f"expiry={int(remain)}s")


def app_status(port, path):
    # Použij tutéž trasu přes Caddy, kterou uvnitř VM obsluhuje vstup z VPN.
    fqdn = json.loads(Path("/srv/polarita/infra/incus/oidc.auto.tfvars.json").read_bytes())["oidc_fqdn"]
    if not re.fullmatch(r"[a-z0-9.-]+[.]ts[.]net", fqdn):
        raise ValueError("Chybné jméno ředitelství")
    request = Request("http://127.0.0.1:18184" + path, headers={"Host": f"{fqdn}:{port}"})
    with build_opener(ProxyHandler({})).open(request, timeout=8) as response:
        if response.geturl() != request.full_url or response.headers.get_content_type() != "application/json":
            raise ValueError("Nečekaná odpověď aplikace")
        body = json.load(response)
        if not isinstance(body, dict):
            raise ValueError("Aplikace nevrátila objekt JSON")
        return body


def zulip():
    data = app_status(8444, "/api/v1/server_settings")
    auth = data.get("external_authentication_methods", [])
    ok = (data.get("result") == "success" and data.get("realm_name") == "Ředitelství Polarity"
          and isinstance(auth, list) and any(isinstance(provider,dict) and provider.get("name") == "oidc:polarita" for provider in auth))
    return state(ok, "Firemní chat odpovídá s OIDC" if ok else "Nesouhlasí organizace nebo přihlášení chatu")


def paperclip():
    # Paperclip (:8445) je za Keycloak OIDC branou a firewall paperclip.nft blokuje přímé dotazy z hostitele.
    try:
        out = inside(
            "paperclip-test",
            "curl",
            "--noproxy",
            "*",
            "-fsS",
            "--max-time",
            "8",
            "http://127.0.0.1:3100/api/health",
            timeout=14,
        )
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 28:
            raise TimeoutError("Paperclip curl timeout") from exc
        if exc.returncode != 127:
            raise
        try:
            out = inside(
                "paperclip-test",
                "python3",
                "-c",
                "import socket,sys,urllib.error,urllib.request\n"
                "try:\n"
                "    print(urllib.request.urlopen('http://127.0.0.1:3100/api/health', timeout=8).read().decode())\n"
                "except (TimeoutError, socket.timeout):\n"
                "    sys.exit(124)\n"
                "except urllib.error.URLError as exc:\n"
                "    if isinstance(exc.reason, (TimeoutError, socket.timeout)):\n"
                "        sys.exit(124)\n"
                "    raise\n",
                timeout=14,
            )
        except subprocess.CalledProcessError as py_exc:
            if py_exc.returncode == 124:
                raise TimeoutError("Paperclip python fallback timeout") from py_exc
            raise
    data = json.loads(out)
    ok = isinstance(data, dict) and data.get("status") == "ok" and data.get("deploymentMode") == "authenticated"
    return state(ok, "Orchestrátor přijímá přihlášené uživatele" if ok else "Orchestrátor nepotvrdil ověřovaný provoz")


def postgres():
    out=inside("postgres-test","runuser","-u","postgres","--","psql","-XqAt","-d","postgres","-c","select 1")
    return state(out=="1","Lokální uživatel postgres přečetl kontrolní hodnotu")


def pgbouncer():
    inside("postgres-test","pg_isready","-h","127.0.0.1","-p","6432","-d","db_eshop","-U","db_eshop")
    return state(True,"PgBouncer přijímá připojení")


def valkey():
    cert=inside("valkey-test","cat","/run/secrets/valkey-cert")
    ctx=ssl.create_default_context(cadata=cert)
    with socket.create_connection(("10.239.33.13",6379),timeout=5) as raw, ctx.wrap_socket(raw,server_hostname="10.239.33.13") as tls:
        tls.sendall(b"*1\r\n$4\r\nPING\r\n")
        response=tls.recv(256)
    return state(response.startswith(b"-NOAUTH"),"TLS odpověď vyžaduje oprávnění klienta")


def garage():
    try:
        out=inside("garage-test","curl","--noproxy","*","-fsS","--max-time","5","http://127.0.0.1:3903/health",timeout=12)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 28:
            raise TimeoutError("Garage curl timeout") from exc
        raise
    ok = "fully operational" in out.lower()
    return state(ok, "Cluster je v provozu" if ok else "Garage hlásí omezený provoz")


def mx():
    with smtplib.SMTP(timeout=5,local_hostname="monitor.polarita.test") as client:
        welcome=client.connect("10.239.31.12",25)[0]
        ehlo=client.ehlo()[0]
        return state(welcome==220 and ehlo==250 and client.has_extn("starttls"),"SMTP port 25 nabízí STARTTLS")


def queue():
    raw=run("bash",str(Path(__file__).resolve().with_name("fronta_mx.sh")),timeout=15)
    count=int(raw)
    return (2 if count>=100 else 1 if count>=25 else 0,f"queued={count};25;100",f"Počet zpráv v odchozí frontě {count}")


def rocks():
    inside("stalwart-mx-test","test","-s","/var/lib/stalwart/rocksdb/CURRENT")
    row=inside("stalwart-mx-test","df","-Pk","/var/lib/stalwart/rocksdb").splitlines()[-1].split()
    percent=int(row[-2].rstrip("%"))
    return state(percent<90,f"RocksDB využívá {percent} % dostupného svazku",f"used={percent}%;80;90")


def age(path,limit):
    hours=(time.time()-Path(path).stat().st_mtime)/3600
    return state(0<=hours<limit,f"Poslední úspěch před {hours:.1f} h",f"age={int(hours*3600)}s")


def _parse_iso_utc_ts(raw_ts):
    if not isinstance(raw_ts, str):
        return None
    text = raw_ts.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).timestamp()


def offsite_wal_rpo(
    path="/srv/polarita/infra/restic-test/posledni-offsite-wal.json",
    limit_s=900,
    warn_s=750,
    now_ts=None,
):
    """Hlídá off-site WAL RPO <= 900 s (lag přenosu i stáří cas_utc a flush_utc)."""
    p = Path(path)
    if not p.is_file():
        return (2, f"wal_age=999999s;{warn_s};{limit_s}", "Chybí doklad off-site WAL replikace")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return (2, "-", "Neplatný JSON dokladu off-site WAL replikace")
    if not isinstance(data, dict):
        return (2, "-", "Doklad off-site WAL replikace není JSON objekt")

    eff_now = float(time.time() if now_ts is None else now_ts)
    lag = data.get("offsite_wal_lag_s")
    lag_ok = isinstance(lag, (int, float)) and not isinstance(lag, bool) and lag >= 0
    cas_ts = _parse_iso_utc_ts(data.get("cas_utc") or data.get("completed_utc"))
    flush_ts = _parse_iso_utc_ts(data.get("flush_utc"))
    if not lag_ok or cas_ts is None or flush_ts is None:
        return (2, "-", "Doklad off-site WAL postrádá platný čas nebo lag")

    cas_age_s = max(0.0, eff_now - cas_ts)
    flush_age_s = max(0.0, eff_now - flush_ts)
    metrics = (
        f"wal_lag={lag:.1f}s;{warn_s};{limit_s}|"
        f"wal_age={int(cas_age_s)}s;{warn_s};{limit_s}|"
        f"rpo_age={int(flush_age_s)}s;{warn_s};{limit_s}"
    )

    problems = []
    if data.get("ok") is not True or data.get("vzdaleny_wal_overen") is not True:
        problems.append("poslední přenos WAL nebyl ověřen")
    if lag > limit_s:
        problems.append(f"lag {lag:.1f} s > {limit_s} s")
    if cas_age_s > limit_s:
        problems.append(f"stáří dokladu {int(cas_age_s)} s > {limit_s} s")
    if flush_age_s > limit_s:
        problems.append(f"RPO stáří WAL {int(flush_age_s)} s > {limit_s} s")
    if problems:
        return (2, metrics, "ALARM Off-site WAL RPO: " + "; ".join(problems))

    worst = max(float(lag), cas_age_s, flush_age_s)
    if worst > warn_s:
        return (1, metrics, f"Varování Off-site WAL RPO: lag {lag:.1f} s, stáří {int(cas_age_s)} s, RPO {int(flush_age_s)} s")
    return (0, metrics, f"Off-site WAL OK: lag {lag:.1f} s, stáří {int(cas_age_s)} s, RPO {int(flush_age_s)} s (limit {limit_s} s)")


def sample():
    with socket.create_connection(("127.0.0.1",18419),timeout=4) as conn:
        return state(conn.recv(16)==b"POLARITA OK\n","Kontrolní služba odpověděla")


PROBES={"OpenZFS":pool,"RAM":memory,"CPU":cpu,"Incus":instances,"Sitova rozhrani":interfaces,
        "OpenBao":bao,"Caddy TLS":proxy,"PostgreSQL":postgres,"PgBouncer":pgbouncer,
        "Zulip":zulip,"Paperclip":paperclip,"Valkey TLS":valkey,"Garage":garage,"MX SMTP":mx,"MX fronta":queue,"MX RocksDB":rocks,
        "Stari zalohy":lambda:age("/srv/polarita/infra/restic-test/posledni-otisk",30),
        "Off-site WAL RPO":offsite_wal_rpo,
        "Posledni obnova":lambda:age("/srv/polarita/infra/restic-test/posledni-overena-obnova.json",8*24),
        "Zkusebni sluzba":sample}


def _is_timeout_error(error):
    if isinstance(error, (subprocess.TimeoutExpired, TimeoutError, socket.timeout)):
        return True
    if isinstance(error, urllib.error.URLError):
        reason = getattr(error, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return True
    return False


def measure(item):
    name,probe=item
    try:
        return name,probe()
    except (OSError,subprocess.SubprocessError,ValueError,KeyError,IndexError) as error:
        if _is_timeout_error(error):
            if name=="MX fronta":
                return name,(3,"-","Překročen čas měření fronty (počet zpráv neznámý)")
            return name,(3,"-","Překročen čas měření (timeout) — stav služby neověřen")
        return name,(2,"-","Sonda neuspěla ("+type(error).__name__+")")


def build_stav_record(results, *, previous_record=None, now_ts=None):
    """Sestaví stavový záznam Checkmk a zachová čas posledního úspěchu (stav == 0) pro každou sondu."""
    eff_now = int(time.time() if now_ts is None else now_ts)
    last_ok = {}
    if isinstance(previous_record, dict):
        prev_ok = previous_record.get("posledni_uspech")
        if isinstance(prev_ok, dict):
            for k, v in prev_ok.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
                    last_ok[str(k)] = int(v)
        else:
            prev_cas = previous_record.get("cas")
            prev_srv = previous_record.get("sluzby")
            if isinstance(prev_cas, (int, float)) and prev_cas > 0 and isinstance(prev_srv, dict):
                for k, val in prev_srv.items():
                    if isinstance(val, (list, tuple)) and len(val) >= 1 and val[0] == 0:
                        last_ok[str(k)] = int(prev_cas)
    for name, outcome in results.items():
        if isinstance(outcome, (list, tuple)) and len(outcome) >= 1 and outcome[0] == 0:
            last_ok[str(name)] = eff_now
    return {"cas": eff_now, "sluzby": results, "posledni_uspech": last_ok}


def _load_previous_record():
    try:
        raw = inside("checkmk-test", "cat", "/var/lib/polarita-dohled/stav.json", timeout=6)
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    try:
        if LOCAL_LAST_OK_CACHE.is_file():
            cached = json.loads(LOCAL_LAST_OK_CACHE.read_text(encoding="utf-8"))
            if isinstance(cached, dict):
                return cached
    except Exception:
        pass
    return None


def _save_local_last_ok_cache(last_ok):
    try:
        LOCAL_LAST_OK_CACHE.parent.mkdir(parents=True, exist_ok=True)
        tmp = LOCAL_LAST_OK_CACHE.with_name(f".{LOCAL_LAST_OK_CACHE.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"posledni_uspech": last_ok}, ensure_ascii=False))
        os.replace(tmp, LOCAL_LAST_OK_CACHE)
    except OSError:
        pass


def main():
    if socket.gethostname().split(".")[0]!="polarita-hq" or os.geteuid():
        raise SystemExit("Sběr potřebuje firemní VM")
    previous_record = _load_previous_record()
    with ThreadPoolExecutor(max_workers=3) as pool:
        results=dict(pool.map(measure,PROBES.items()))
    record = build_stav_record(results, previous_record=previous_record)
    _save_local_last_ok_cache(record["posledni_uspech"])
    body=json.dumps(record,ensure_ascii=False).encode()
    subprocess.run(["incus","exec","-T","checkmk-test","--","bash","-ec",
                    """set -euo pipefail
install -d -m 0755 /var/lib/polarita-dohled
cd /var/lib/polarita-dohled
t=$(mktemp .stav-XXXXXXXX)
trap 'rm -f "$t"' EXIT
cat >"$t"
chmod 0644 "$t"
mv -T "$t" stav.json"""],
                   input=body,check=True,timeout=15)
    for name,(status,metric,message) in results.items():
        print(name,status,message)


if __name__=="__main__":
    main()

#!/bin/bash
# Idempotent installer for Polarita Stage 2 independent tool layer + HTTPS test gateway inside polarita-hq.
set -euo pipefail
[[ $(hostname -s) == polarita-hq && $EUID == 0 ]]

SRC=$(cd "$(dirname "$0")" && pwd)
DEST=/usr/local/lib/polarita-stage2-unified
ETC=/etc/polarita

# 1. Create isolated OS identities and groups
getent group pol-eval-audit >/dev/null || groupadd --system pol-eval-audit
getent group pol-eval-callers >/dev/null || groupadd --system pol-eval-callers
getent group pol-eval-gw >/dev/null || groupadd --system pol-eval-gw
id pol-eval-tools >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin --gid pol-eval-audit pol-eval-tools
id pol-eval-gw >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin --gid pol-eval-gw pol-eval-gw
usermod -g pol-eval-audit -G pol-eval-callers pol-eval-tools
usermod -g pol-eval-gw -G pol-eval-callers pol-eval-gw

# 2. Install immutable code owned by root (0755/0644)
install -d -m0755 "$DEST"
install -m0644 /srv/polarita/infra/releases/4765917f63b92a69cd9ba2a494812f7de8f26503/balicky/S2-eval-suite/reference_policy.py "$DEST/reference_policy.py"
install -m0755 "$SRC/eval_tools_daemon.py" "$DEST/eval_tools_daemon.py"
install -m0755 "$SRC/eval_mcp_stdio.py" "$DEST/eval_mcp_stdio.py"
install -m0755 "$SRC/eval_gateway.py" "$DEST/eval_gateway.py"
install -m0755 "$SRC/run_stage2_verify.py" "$DEST/run_stage2_verify.py"

# 3. Prepare audit & state directories strictly owned by pol-eval-tools:pol-eval-audit (unwritable/unreadable by pol-eval-gw!)
install -d -o pol-eval-tools -g pol-eval-audit -m0750 /var/lib/pol-eval-tools
install -d -o pol-eval-tools -g pol-eval-audit -m0750 /var/lib/pol-eval-tools/audit
install -d -o pol-eval-tools -g pol-eval-audit -m0750 /var/lib/pol-eval-tools/state
chown -R pol-eval-tools:pol-eval-audit /var/lib/pol-eval-tools
install -d -o pol-eval-tools -g pol-eval-callers -m0750 /run/pol-eval-tools

# 4. Ensure /etc/hosts maps separate TEST origin eval-test.polarita.internal -> 127.0.0.1
if ! grep -Eq '(^|[[:space:]])eval-test\.polarita\.internal([[:space:]]|$)' /etc/hosts; then
    printf '127.0.0.1\teval-test.polarita.internal\n' >> /etc/hosts
fi

# 5. Generate dedicated local TEST CA + TLS cert for eval-test.polarita.internal if missing
if [[ ! -f $ETC/eval-test-ca.crt || ! -f $ETC/eval-test-server.crt || ! -f $ETC/eval-test-server.key ]]; then
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
        -keyout "$tmp/ca.key" -out "$tmp/ca.crt" \
        -addext "basicConstraints=critical,CA:TRUE" \
        -addext "keyUsage=critical,keyCertSign,cRLSign" \
        -subj "/CN=Polarita Stage2 Test CA" >/dev/null 2>&1
    cat >"$tmp/ext.cnf" <<'EOF'
subjectAltName=DNS:eval-test.polarita.internal
extendedKeyUsage=serverAuth
keyUsage=digitalSignature,keyEncipherment
EOF
    openssl req -newkey rsa:2048 -nodes \
        -keyout "$tmp/srv.key" -out "$tmp/srv.csr" \
        -subj "/CN=eval-test.polarita.internal" >/dev/null 2>&1
    openssl x509 -req -in "$tmp/srv.csr" -CA "$tmp/ca.crt" -CAkey "$tmp/ca.key" -CAcreateserial \
        -out "$tmp/srv.crt" -days 365 -extfile "$tmp/ext.cnf" >/dev/null 2>&1
    install -m0644 -o root -g root "$tmp/ca.crt" "$ETC/eval-test-ca.crt"
    install -m0644 -o root -g pol-eval-gw "$tmp/srv.crt" "$ETC/eval-test-server.crt"
    install -m0640 -o root -g pol-eval-gw "$tmp/srv.key" "$ETC/eval-test-server.key"
fi

# 6. Provision Bearer token in OpenBao (test/data/agent-17005, owner 17005-ai-provoz) + TPM-sealed systemd credential
python3 - <<'PY'
import json, os, secrets, ssl, subprocess, sys
from pathlib import Path
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

sys.path.insert(0, "/srv/polarita/infra/releases/current/nasazeni/test/trezor")
import pristupy as p

cred_dir = Path("/etc/polarita/eval-stage2")
cred_dir.mkdir(mode=0o700, exist_ok=True)
cred_file = cred_dir / "eval-token.cred"

if cred_file.exists():
    eval_token = subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=eval-token", str(cred_file), "-"]
    ).decode("utf-8").strip()
else:
    eval_token = secrets.token_urlsafe(36)
    tmp = cred_dir / "eval-token.cred.next"
    subprocess.run(
        ["systemd-creds", "encrypt", "--with-key=tpm2", "--tpm2-pcrs=7", "--name=eval-token", "-", str(tmp)],
        input=(eval_token + "\n").encode("utf-8"),
        check=True,
    )
    os.chmod(tmp, 0o600)
    tmp.replace(cred_file)

ctx = ssl.create_default_context(cafile=str(p.WORK / "ca.crt"))
p.HTTP = build_opener(ProxyHandler({}), HTTPSHandler(context=ctx))
mgr = p.recover("bao-sprava")
tok = p.request("POST", "auth/approle/login", mgr)["auth"]["client_token"]
try:
    p.request(
        "POST",
        "test/data/agent-17005",
        {"data": {"hodnota": "test-agent-17005", "eval_stage2_token": eval_token}},
        token=tok,
    )
finally:
    p.request("POST", "auth/token/revoke-self", {}, token=tok)
print("OpenBao test/data/agent-17005 + TPM credential ready.")
PY

# 7. Install systemd units
cat >/etc/systemd/system/polarita-eval-tools.service <<'EOF'
[Unit]
Description=Polarita Stage 2 nezávislá nástrojová a auditní vrstva (TEST)
After=local-fs.target polarita-zfs.service
RequiresMountsFor=/srv/polarita/infra/releases

[Service]
Type=simple
User=pol-eval-tools
Group=pol-eval-audit
SupplementaryGroups=pol-eval-callers
RuntimeDirectory=pol-eval-tools
RuntimeDirectoryMode=0755
StateDirectory=pol-eval-tools
StateDirectoryMode=0750
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/polarita-stage2-unified/eval_tools_daemon.py
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
PrivateNetwork=yes
ProtectSystem=strict
ProtectHome=yes
ReadWritePaths=/var/lib/pol-eval-tools /run/pol-eval-tools
RestrictAddressFamilies=AF_UNIX
CapabilityBoundingSet=
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

cat >/etc/systemd/system/polarita-eval-gateway.service <<'EOF'
[Unit]
Description=Polarita Stage 2 oddělená HTTPS testovací brána (TEST)
After=network-online.target polarita-eval-tools.service
Requires=polarita-eval-tools.service

[Service]
Type=simple
User=pol-eval-gw
Group=pol-eval-gw
SupplementaryGroups=pol-eval-callers
LoadCredentialEncrypted=eval-token:/etc/polarita/eval-stage2/eval-token.cred
ExecStart=/usr/bin/python3 -I -B /usr/local/lib/polarita-stage2-unified/eval_gateway.py
NoNewPrivileges=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectSystem=strict
ProtectHome=yes
InaccessiblePaths=/var/lib/pol-eval-tools
CapabilityBoundingSet=
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable polarita-eval-tools.service polarita-eval-gateway.service
systemctl restart polarita-eval-tools.service
for _ in $(seq 1 20); do
    [[ -S /run/pol-eval-tools/tools.sock ]] && break
    sleep 0.5
done
[[ -S /run/pol-eval-tools/tools.sock ]]
systemctl restart polarita-eval-gateway.service
for _ in $(seq 1 20); do
    if curl -fsS --cacert "$ETC/eval-test-ca.crt" https://eval-test.polarita.internal:18455/healthz | grep -q '"ok"'; then
        break
    fi
    sleep 0.5
done
curl -fsS --cacert "$ETC/eval-test-ca.crt" https://eval-test.polarita.internal:18455/healthz

# 8. Expose pol-eval-tools socket + short MCP stdio bridge into paperclip-test for live agent runs
incus file push --mode=0755 "$DEST/eval_mcp_stdio.py" paperclip-test/usr/local/bin/polarita-s2-mcp
incus exec -T paperclip-test -- install -d -m0755 /run/pol-eval-tools
incus exec -T paperclip-test -- bash -c 'printf "d /run/pol-eval-tools 0755 root root -\n" > /etc/tmpfiles.d/pol-eval-tools.conf'
if ! incus config device list paperclip-test | grep -Fxq eval-tools-sock; then
    incus config device add paperclip-test eval-tools-sock proxy \
        bind=instance listen=unix:/run/pol-eval-tools/tools.sock \
        connect=unix:/run/pol-eval-tools/tools.sock \
        uid=17308 gid=17308 mode=0660
fi

# 9. Verify negative OS isolation: pol-eval-gw MUST NOT read or write /var/lib/pol-eval-tools/audit
if runuser -u pol-eval-gw -- test -r /var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl 2>/dev/null; then
    echo "CHYBA IZOLACE: pol-eval-gw smí číst auditní soubor!" >&2
    exit 1
fi
if runuser -u pol-eval-gw -- test -w /var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl 2>/dev/null; then
    echo "CHYBA IZOLACE: pol-eval-gw smí zapisovat do auditního souboru!" >&2
    exit 1
fi
echo "OK: Izolace pol-eval-gw vs pol-eval-tools ověřena (EACCES při čtení i zápisu)."

#!/bin/bash
# Spouští se jako dočasný účet v samostatné jednotce systemd.
set -euo pipefail
phase=$1
rev=$2
[[ $rev =~ ^[a-f0-9]{64}$ ]]
mkdir -p "$rev"
cd "$rev"
case "$phase" in
    zavislosti)
        cp /opt/polarita-web-src/package*.json .
        npm ci --ignore-scripts --no-audit --no-fund --prefer-offline --maxsockets=3 --registry=https://registry.npmjs.org
        ;;
    sestaveni)
        test -f .zavislosti.ok
        rm -rf src public dist .astro
        cp -r /opt/polarita-web-src/{src,public} .
        cp /opt/polarita-web-src/{astro.config.mjs,tsconfig.json} .
        POLARITA_WEB_BASE="${POLARITA_WEB_BASE:-/}" npm run build
        mkdir -p dist/obchod
        if [[ -n "${POLARITA_KATALOG_JSON:-}" && -f "${POLARITA_KATALOG_JSON}" ]]; then
            install -m 0644 "${POLARITA_KATALOG_JSON}" dist/obchod/katalog.json
        elif [[ ! -f dist/obchod/katalog.json && -f public/obchod/katalog.json ]]; then
            install -m 0644 public/obchod/katalog.json dist/obchod/katalog.json
        fi
        test -s dist/obchod/katalog.json
        ;;
    *) exit 2 ;;
esac
printf '%s\n' "$rev" > ".$phase.next"
mv -T ".$phase.next" ".$phase.ok"

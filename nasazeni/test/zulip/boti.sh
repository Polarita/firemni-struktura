#!/bin/bash
set -euo pipefail
mode=live
if (( $# > 1 )); then
    echo "Použití: $0 [--read-only|--pouze-cteni]" >&2
    exit 2
elif (( $# == 1 )); then
    case "$1" in
        --read-only|--pouze-cteni)
            mode=read_only
            ;;
        *)
            echo "Neznámý parametr: $1 (povoleno: --read-only, --pouze-cteni)" >&2
            exit 2
            ;;
    esac
fi
[[ $(hostname -s) == polarita-hq && $EUID == 0 ]]
src=$(cd "$(dirname "$0")" && pwd)
work=/srv/polarita/infra/zulip-test
if [[ "$mode" == read_only ]]; then
    incus exec -T zulip-test -- runuser -u zulip -- env POLARITA_ZULIP_READ_ONLY=1 \
        /home/zulip/deployments/current/manage.py shell \
        -c 'import sys; sys.argv=["zkouska_botu.py","--read-only"]; exec(compile(sys.stdin.read(),"zkouska_botu.py","exec"))' \
        <"$src/zkouska_botu.py"
    exit 0
fi
exec 9>"$work/.organizace"
flock 9
install -m 0644 "$src/zkouska_botu.py" "$work/conf/"
incus exec -T zulip-test -- runuser -u zulip -- /home/zulip/deployments/current/manage.py shell \
    -c 'exec(compile(open("/etc/polarita-zulip/zkouska_botu.py").read(),"/etc/polarita-zulip/zkouska_botu.py","exec"))'

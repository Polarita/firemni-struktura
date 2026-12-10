#!/bin/bash
set -euo pipefail

PYTHON_BIN="${PYTHON_BIN:-python3}"

build_dist_filelist() {
    local dist_dir="$1"
    (cd "$dist_dir" && find . -type f | LC_ALL=C sort)
}

build_dist_manifest() {
    local dist_dir="$1"
    (cd "$dist_dir" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum)
}

stage_and_verify_release() {
    local out_dir="$1"
    local src_prep_dir="$2"
    local apps_dir="$3"
    local rev="$4"
    local over_py="$5"

    if [[ ! -d $out_dir ]]; then
        echo "Chybí sestavený adresář dist: $out_dir" >&2
        return 1
    fi

    install -d -m 0755 "$apps_dir/releases"
    local ts
    ts=$(date -u +%Y%m%dT%H%M%SZ)
    local stage_dir
    stage_dir=$(mktemp -d "$apps_dir/releases/release-${ts}-XXXXXXXX")

    local status=0
    if ! cp -a -- "$src_prep_dir/." "$stage_dir/"; then
        rm -rf -- "$stage_dir"
        return 1
    fi
    rm -rf -- "$stage_dir/dist"
    mkdir -p "$stage_dir/dist"
    if ! cp -a -- "$out_dir/." "$stage_dir/dist/"; then
        rm -rf -- "$stage_dir"
        return 1
    fi
    find "$stage_dir/dist" -type d -exec chmod 0755 {} +
    find "$stage_dir/dist" -type f -exec chmod 0644 {} +

    # Ověř úplnou shodu seznamu souborů mezi sestaveným výstupem Astro a staging adresářem.
    if ! diff -u <(build_dist_filelist "$out_dir") <(build_dist_filelist "$stage_dir/dist") >&2; then
        rm -rf -- "$stage_dir"
        return 1
    fi

    # Ověř celý připravený staging adresář pomocí over.py ještě před přepnutím vydání (X12: zachovej skutečný návratový kód).
    local rc=0
    "$PYTHON_BIN" "$over_py" "$stage_dir/dist" "$stage_dir/src/cenik-verejny.json" || rc=$?
    if [[ "$rc" -ne 0 ]]; then
        rm -rf -- "$stage_dir"
        return "$rc"
    fi

    local release="$apps_dir/releases/$rev"
    if [[ -e $release ]]; then
        local old_release="$apps_dir/releases/.obsolete-${rev}-${ts}-$$"
        mv -T "$release" "$old_release"
        if ! mv -T "$stage_dir" "$release"; then
            mv -T "$old_release" "$release" || true
            rm -rf -- "$stage_dir"
            return 1
        fi
        rm -rf -- "$old_release"
    else
        mv -T "$stage_dir" "$release"
    fi
    return 0
}

switch_current_symlink() {
    local apps_dir="$1"
    local rev="$2"
    local over_py="$3"
    local release="$apps_dir/releases/$rev"

    # Odkaz current se smí přepnout výhradně po úspěšné kontrole over.py nad cílovým vydáním.
    "$PYTHON_BIN" "$over_py" "$release/dist" "$release/src/cenik-verejny.json"
    ln -sfn "releases/$rev" "$apps_dir/.current-next"
    mv -Tf "$apps_dir/.current-next" "$apps_dir/current"
}

verify_vm_dist() {
    local dist_dir="$1"
    local vm_dir="$2"
    shift 2
    local inside=("$@")
    local expected_files actual_files
    expected_files=$(build_dist_filelist "$dist_dir")
    actual_files=$("${inside[@]}" sh -ec 'cd "$1" && find . -type f | LC_ALL=C sort' web "$vm_dir")
    if [[ "$expected_files" != "$actual_files" ]]; then
        echo "Seznam souborů v cílovém adresáři $vm_dir se liší od ověřeného dist/." >&2
        return 1
    fi
    build_dist_manifest "$dist_dir" | "${inside[@]}" sh -ec 'cd "$1"; sha256sum -c - >/dev/null' web "$vm_dir"
}

main() {
    [[ $(hostname -s) == polarita-hq && $EUID == 0 ]]
    local src apps node tmp rev release release_valid
    src=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
    apps=/srv/polarita/apps/web-polarita-cz
    node=/srv/polarita/infra/paperclip-test/distribuce/node-v24.22.3-linux-x64
    [[ $("$node/bin/node" --version) == v24.22.3 ]]
    install -d -m 0755 "$apps/releases" "$apps/podklady"
    exec 9>"$apps/.instalace"
    flock 9
    tmp=$(mktemp -d "$apps/.priprava-XXXXXXXX")
    trap 'rm -rf -- "${tmp:-}"' EXIT
    install -m0644 "$src"/{package.json,package-lock.json,astro.config.mjs,tsconfig.json,sestav.sh} "$tmp/"
    cp -r "$src/src" "$src/public" "$tmp/"
    "$PYTHON_BIN" -B - "$src/../../../balicky/S3-konfigurator-a-tarify" > "$tmp/src/cenik-verejny.json" <<'PY'
import json,sys
sys.path.insert(0,sys.argv[1])
from pricing import load_price_list, public_price_list
data=public_price_list(load_price_list())
if not data["meta"]["approved"]:
    raise ValueError("Chybí schválená verze zdroje cen.")
print(json.dumps(data,ensure_ascii=False))
PY
    find "$tmp" -type d -exec chmod 0755 {} +
    find "$tmp" -type f -exec chmod 0644 {} +
    rev=$(cd "$tmp" && find . -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
    release="$apps/releases/$rev"
    release_valid=0
    if [[ -d $release && -d $release/dist && -f $release/src/cenik-verejny.json ]]; then
        if "$PYTHON_BIN" "$src/over.py" "$release/dist" "$release/src/cenik-verejny.json" >/dev/null 2>&1; then
            release_valid=1
        fi
    fi
    if [[ $release_valid -ne 1 ]]; then
        exec 8>/run/polarita-test-zatez.lock
        flock 8
        local cache source_dir
        cache=/var/cache/polarita-web-build
        source_dir="$apps/podklady/$rev"
        if [[ ! -d $source_dir ]]; then
            cp -r "$tmp" "$tmp-podklad"
            mv -T "$tmp-podklad" "$source_dir"
        fi
        local build=(systemd-run --quiet --no-block -p Type=exec -p RemainAfterExit=yes -p DynamicUser=yes -p User=polarita-web-build
            -p CacheDirectory=polarita-web-build -p "WorkingDirectory=$cache" -p PrivateTmp=yes -p PrivateDevices=yes
            -p ProtectSystem=strict -p ProtectHome=yes -p NoNewPrivileges=yes -p Nice=12 -p CPUQuota=90%
            -p MemoryMax=750M -p "BindReadOnlyPaths=$node:/opt/node $source_dir:/opt/polarita-web-src"
            -E PATH=/opt/node/bin:/usr/bin:/bin -E "HOME=$cache" -E ASTRO_TELEMETRY_DISABLED=1
            -E NODE_OPTIONS=--max-old-space-size=450)
        local phase unit stamp phase_options sub
        for phase in zavislosti sestaveni; do
            unit="polarita-web-$phase-$rev.service"
            stamp="$cache/$rev/.$phase.ok"
            if [[ -f $stamp && $(cat "$stamp") == "$rev" ]]; then continue; fi
            if systemctl is-failed --quiet "$unit"; then systemctl reset-failed "$unit"; fi
            if [[ $(systemctl show -p LoadState --value "$unit") == not-found ]]; then
                phase_options=()
                if [[ $phase == sestaveni ]]; then
                    # CacheDirectory dynamického účtu má noexec. CLI a nativní moduly potřebuje až offline sestavení.
                    phase_options=(-p PrivateNetwork=yes -p "ExecPaths=$(realpath "$cache")/$rev/node_modules")
                fi
                "${build[@]}" --unit="$unit" "${phase_options[@]}" /bin/bash /opt/polarita-web-src/sestav.sh "$phase" "$rev" ||
                    systemctl cat "$unit" >/dev/null
            fi
            while true; do
                if [[ -f $stamp && $(cat "$stamp") == "$rev" ]]; then break; fi
                if sub=$(systemctl show -p SubState --value "$unit"); then
                    case "$sub" in
                        failed|dead|exited)
                            if [[ -f $stamp && $(cat "$stamp") == "$rev" ]]; then break; fi
                            journalctl -u "$unit" -n 15 --no-pager
                            exit 1 ;;
                    esac
                fi
                sleep 3
            done
            systemctl stop "$unit"
        done
        local out="$cache/$rev/dist"
        "$PYTHON_BIN" "$src/over.py" "$out" "$tmp/src/cenik-verejny.json"
        stage_and_verify_release "$out" "$tmp" "$apps" "$rev" "$src/over.py"
        flock -u 8
    fi
    "$PYTHON_BIN" "$src/over.py" "$release/dist" "$release/src/cenik-verejny.json"

    local vm=reditelstvi-test
    [[ $(incus config get "$vm" user.polarita.role) == "$vm" ]]
    bash "$src/typst.sh"
    local web=/usr/local/share/polarita-web
    local inside=(incus exec -T "$vm" --)
    "${inside[@]}" mkdir -p "$web"

    local vm_valid=0
    if "${inside[@]}" test -d "$web/$rev"; then
        if verify_vm_dist "$release/dist" "$web/$rev" "${inside[@]}" >/dev/null 2>&1; then
            vm_valid=1
        fi
    fi
    if [[ $vm_valid -ne 1 ]]; then
        local vm_ts vm_stage
        vm_ts=$(date -u +%Y%m%dT%H%M%SZ)
        vm_stage="$web/release-${vm_ts}-${rev:0:12}"
        "${inside[@]}" rm -rf -- "$vm_stage"
        "${inside[@]}" mkdir -p "$vm_stage"
        tar -cf - -C "$release/dist" . | "${inside[@]}" tar xf - -C "$vm_stage"
        if ! verify_vm_dist "$release/dist" "$vm_stage" "${inside[@]}"; then
            "${inside[@]}" rm -rf -- "$vm_stage"
            exit 1
        fi
        if "${inside[@]}" test -d "$web/$rev"; then
            local vm_old="$web/.obsolete-${rev}-${vm_ts}"
            "${inside[@]}" mv -T "$web/$rev" "$vm_old"
            "${inside[@]}" mv -T "$vm_stage" "$web/$rev"
            "${inside[@]}" rm -rf -- "$vm_old"
        else
            "${inside[@]}" mv -T "$vm_stage" "$web/$rev"
        fi
    fi
    verify_vm_dist "$release/dist" "$web/$rev" "${inside[@]}"
    "${inside[@]}" sh -ec 'cd "$1"; ln -sfn "$2" .current-next; mv -Tf .current-next current' web "$web" "$rev"
    switch_current_symlink "$apps" "$rev" "$src/over.py"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main "$@"
fi

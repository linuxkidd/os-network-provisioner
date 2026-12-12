#!/usr/bin/env bash
# OPNsense test VM for os-network-provisioner.
#
#   tests/vm/vm.sh fetch [VERSION]   download + verify the nano image (default: latest release)
#   tests/vm/vm.sh build             build the "golden" image (SSH, Kea, groups, API keys)
#   tests/vm/vm.sh start             boot a throw-away copy of the golden image
#   tests/vm/vm.sh deploy            copy the plugin from src/ into the running VM
#   tests/vm/vm.sh test [ARGS]       run the test suite (ARGS go to unittest, e.g. -k dhcp)
#   tests/vm/vm.sh all               start + deploy + test + stop (exit code = test result)
#   tests/vm/vm.sh screenshots       fresh VM + deploy, regenerate docs/screenshots (needs Firefox)
#   tests/vm/vm.sh stop | status | ssh [CMD] | console | destroy
#
# Environment:
#   NPV_VM_DIR      work dir for images/keys/logs  (default ~/.cache/opnsense-vm)
#   NPV_VERSION     OPNsense version               (default: latest on the mirror)
#   NPV_SSH_PORT    host port -> guest LAN :22     (default 10022)
#   NPV_HTTPS_PORT  host port -> guest LAN :443    (default 10443)
#   NPV_MEM / NPV_CPUS                              (default 2048 / 2)
#   KEEP=1          `start` reuses the existing run disk instead of a fresh copy
#
# Network layout (QEMU user-mode networking, no root needed):
#   vtnet0 = LAN 192.168.1.1/24 (host reaches it via the forwarded ports above)
#   vtnet1 = WAN, DHCP from QEMU (10.0.2.0/24, NAT to the internet)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
VM_DIR="${NPV_VM_DIR:-$HOME/.cache/opnsense-vm}"
SSH_PORT="${NPV_SSH_PORT:-10022}"
HTTPS_PORT="${NPV_HTTPS_PORT:-10443}"
MEM="${NPV_MEM:-2048}"
CPUS="${NPV_CPUS:-2}"
MIRROR="https://pkg.opnsense.org/releases/mirror"
ROOT_PW="opnsense"

KEY="$VM_DIR/id_ed25519"
PIDFILE="$VM_DIR/qemu.pid"
CONSOLE_SOCK="$VM_DIR/console.sock"
SERIAL_LOG="$VM_DIR/serial.log"
CONSOLE=(python3 -I "$HERE/console.py" "$CONSOLE_SOCK")
SSH_OPTS=(-i "$KEY" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o ConnectTimeout=10)

log() { printf '\033[1;34m==>\033[0m %s\n' "$*" >&2; }
die() { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

mkdir -p "$VM_DIR"

version() {
    if [[ -n "${NPV_VERSION:-}" ]]; then echo "$NPV_VERSION"; return; fi
    if [[ -f "$VM_DIR/version" ]]; then cat "$VM_DIR/version"; return; fi
    latest_version
}

latest_version() {
    curl -sfL "$MIRROR/" | grep -oE 'OPNsense-[0-9]+\.[0-9]+(\.[0-9]+)?-nano-amd64\.img\.bz2' \
        | sed -E 's/OPNsense-(.*)-nano-amd64.img.bz2/\1/' | sort -V | tail -1
}

base_img()   { echo "$VM_DIR/base-$(version).qcow2"; }
golden_img() { echo "$VM_DIR/golden-$(version).qcow2"; }
run_img()    { echo "$VM_DIR/run.qcow2"; }

is_running() { [[ -f "$PIDFILE" ]] && kill -0 "$(cat "$PIDFILE")" 2>/dev/null; }

guest() {  # run a /bin/sh script in the guest (args, or stdin when no args)
    if [[ $# -gt 0 ]]; then
        printf '%s\n' "$*" | ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1 /bin/sh -s
    else
        ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1 /bin/sh -s
    fi
}

guest_put() {  # guest_put LOCAL REMOTE
    scp -q "${SSH_OPTS[@]}" -P "$SSH_PORT" "$1" "root@127.0.0.1:$2"
}

wait_for() {  # wait_for SECONDS DESCRIPTION COMMAND...
    local secs="$1" what="$2"; shift 2
    local end=$((SECONDS + secs))
    until "$@" >/dev/null 2>&1; do
        is_running || die "VM exited while waiting for $what (see $SERIAL_LOG)"
        (( SECONDS < end )) || die "timed out after ${secs}s waiting for $what (see $SERIAL_LOG)"
        sleep 3
    done
}

boot() {  # boot DISK
    is_running && die "a VM is already running (pid $(cat "$PIDFILE")); run '$0 stop' first"
    rm -f "$CONSOLE_SOCK" "$VM_DIR/monitor.sock"
    : > "$SERIAL_LOG"
    local accel=kvm
    [[ -w /dev/kvm ]] || { log "no /dev/kvm access, falling back to slow TCG emulation"; accel=tcg; }
    qemu-system-x86_64 -name npv-opnsense -machine "q35,accel=$accel" -cpu max -smp "$CPUS" -m "$MEM" \
        -drive "file=$1,if=virtio,format=qcow2" \
        -netdev "user,id=lan,net=192.168.1.0/24,host=192.168.1.2,dhcpstart=192.168.1.240,hostfwd=tcp:127.0.0.1:${HTTPS_PORT}-192.168.1.1:443,hostfwd=tcp:127.0.0.1:${SSH_PORT}-192.168.1.1:22" \
        -device virtio-net-pci,netdev=lan,mac=52:54:00:4e:50:01 \
        -netdev user,id=wan -device virtio-net-pci,netdev=wan,mac=52:54:00:4e:50:02 \
        -chardev "socket,id=ser0,path=$CONSOLE_SOCK,server=on,wait=off,logfile=$SERIAL_LOG" -serial chardev:ser0 \
        -monitor "unix:$VM_DIR/monitor.sock,server=on,wait=off" \
        -display none -daemonize -pidfile "$PIDFILE"
    log "VM booting (pid $(cat "$PIDFILE")); serial log: $SERIAL_LOG"
}

ssh_ready() { guest true; }
api_ready() {
    local key; key="$(python3 -c 'import json,sys; c=json.load(open(sys.argv[1]))["root"]; print(c["key"]+":"+c["secret"])' "$VM_DIR/creds.json")"
    curl -skf -u "$key" "https://127.0.0.1:${HTTPS_PORT}/api/kea/service/status" | grep -q running
}

cmd_fetch() {
    local v="${1:-${NPV_VERSION:-}}"
    [[ -n "$v" ]] || v="$(latest_version)"
    [[ -n "$v" ]] || die "could not determine the latest OPNsense version from $MIRROR"
    local dl="$VM_DIR/dl" img="OPNsense-$v-nano-amd64.img"
    mkdir -p "$dl"
    if [[ ! -f "$VM_DIR/base-$v.qcow2" ]]; then
        log "downloading OPNsense $v nano image"
        for f in "$img.bz2" "$img.sig" "OPNsense-$v-checksums-amd64.sha256" "OPNsense-$v.pub"; do
            if [[ ! -f "$dl/$f" ]]; then
                curl -fSL --progress-bar -o "$dl/$f.part" "$MIRROR/$f" || die "download failed: $f"
                mv -f "$dl/$f.part" "$dl/$f"
            fi
        done
        log "verifying checksum"
        local want; want="$(grep -F "($img.bz2)" "$dl/OPNsense-$v-checksums-amd64.sha256" | awk '{print $NF}')"
        [[ -n "$want" ]] || die "no checksum for $img.bz2"
        echo "$want  $dl/$img.bz2" | sha256sum -c --quiet - || die "checksum mismatch for $img.bz2"
        log "decompressing"
        bunzip2 -kf "$dl/$img.bz2"
        log "verifying signature"
        openssl base64 -d -in "$dl/$img.sig" -out "$dl/$img.sig.bin"
        openssl dgst -sha256 -verify "$dl/OPNsense-$v.pub" -signature "$dl/$img.sig.bin" "$dl/$img" >/dev/null \
            || die "signature verification failed for $img"
        log "converting to qcow2"
        qemu-img convert -f raw -O qcow2 "$dl/$img" "$VM_DIR/base-$v.qcow2"
        rm -f "$dl/$img" "$dl/$img.sig.bin"
    fi
    echo "$v" > "$VM_DIR/version"
    log "base image ready: $VM_DIR/base-$v.qcow2"
}

cmd_build() {
    [[ -f "$(base_img)" ]] || cmd_fetch
    local golden; golden="$(golden_img)"
    [[ -f "$KEY" ]] || ssh-keygen -q -t ed25519 -N '' -C npv-test-harness -f "$KEY"
    rm -f "$golden"
    qemu-img create -q -f qcow2 -b "$(base_img)" -F qcow2 "$golden" 8G
    boot "$golden"

    log "waiting for the console login prompt (first boot assigns interfaces, ~2 min)"
    wait_for 600 "login prompt" grep -qa 'login:' "$SERIAL_LOG"
    sleep 2
    log "stage 1 (serial console): enable SSH, install harness key"
    "${CONSOLE[@]}" login "$ROOT_PW"
    "${CONSOLE[@]}" push "$HERE/guest/bootstrap.php" /tmp/bootstrap.php
    "${CONSOLE[@]}" push "$KEY.pub" /tmp/npv_id.pub
    "${CONSOLE[@]}" run 'php /tmp/bootstrap.php /tmp/npv_id.pub && /usr/local/opnsense/scripts/auth/sync_user.php -u root >/dev/null && configctl openssh restart'

    log "waiting for SSH"
    wait_for 120 "SSH" ssh_ready
    log "stage 2 (ssh): Kea, firewall groups, API users"
    guest_put "$HERE/guest/golden_setup.php" /tmp/golden_setup.php
    guest 'php /tmp/golden_setup.php base' > "$VM_DIR/creds.json.new"
    python3 -c 'import json,sys; json.load(open(sys.argv[1]))["root"]["key"]' "$VM_DIR/creds.json.new" \
        || die "golden_setup did not return credentials: $(cat "$VM_DIR/creds.json.new")"
    mv -f "$VM_DIR/creds.json.new" "$VM_DIR/creds.json"
    chmod 600 "$VM_DIR/creds.json"
    guest 'set -e
        configctl interface invoke registration >/dev/null
        php /tmp/golden_setup.php rules >/dev/null
        configctl template reload OPNsense/Dnsmasq >/dev/null
        configctl dnsmasq stop >/dev/null || true
        configctl template reload OPNsense/Kea >/dev/null
        configctl kea restart >/dev/null
        configctl filter reload >/dev/null
        rm -f /tmp/golden_setup.php /tmp/bootstrap.php /tmp/npv_id.pub'
    wait_for 60 "Kea via the API" api_ready

    log "shutting down golden image"
    guest 'shutdown -p now' >/dev/null 2>&1 || true
    local end=$((SECONDS + 180))
    while is_running && (( SECONDS < end )); do sleep 2; done
    is_running && { log "forcing power off"; kill "$(cat "$PIDFILE")"; sleep 2; }
    rm -f "$PIDFILE"
    log "golden image ready: $golden"
}

cmd_start() {
    local golden; golden="$(golden_img)"
    [[ -f "$golden" ]] || die "no golden image for $(version); run '$0 build' first"
    if [[ "${KEEP:-0}" != 1 || ! -f "$(run_img)" ]]; then
        rm -f "$(run_img)"
        qemu-img create -q -f qcow2 -b "$golden" -F qcow2 "$(run_img)"
    fi
    boot "$(run_img)"
    log "waiting for SSH and the API"
    wait_for 600 "SSH" ssh_ready
    wait_for 180 "API" api_ready
    log "VM ready: https://127.0.0.1:${HTTPS_PORT}  (root / $ROOT_PW), ssh: $0 ssh"
}

cmd_stop() {
    if ! is_running; then log "VM not running"; rm -f "$PIDFILE"; return 0; fi
    guest 'shutdown -p now' >/dev/null 2>&1 || true
    local end=$((SECONDS + 120))
    while is_running && (( SECONDS < end )); do sleep 2; done
    if is_running; then log "forcing power off"; kill "$(cat "$PIDFILE")"; sleep 2; fi
    rm -f "$PIDFILE"
    log "VM stopped"
}

cmd_deploy() {
    is_running || die "VM not running"
    log "copying plugin files into the guest"
    # Archive regular files only (so no directory modes are applied over
    # /usr/local), owned by root and world-readable as in a real package.
    (cd "$REPO/src" && find . -type f -print0 \
        | tar --null -T - --owner=0 --group=0 --mode='u=rwX,go=rX' -cf -) \
        | guest_tar_extract
    guest_put "$HERE/guest/grant_priv.php" /tmp/grant_priv.php
    guest 'set -e
        rm -f /var/lib/php/tmp/opnsense_acl_cache.json /var/lib/php/tmp/opnsense_menu_cache.xml
        rc=0
        for f in $(find /usr/local/opnsense/mvc/app -path "*NetworkProvisioner*" -name "*.php") /usr/local/etc/inc/plugins.inc.d/networkprovisioner.inc; do
            php -d error_reporting=-1 -l "$f" >/dev/null || rc=1
        done
        php /tmp/grant_priv.php npv_operator page-interfaces-networkprovisioner
        rm -f /tmp/grant_priv.php
        exit $rc' || die "deploy failed (PHP lint or privilege grant)"
    log "plugin deployed"
}

guest_tar_extract() {
    ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1 'tar -C /usr/local -xf -'
}

cmd_test() {
    is_running || die "VM not running"
    NPV_VM_DIR="$VM_DIR" NPV_SSH_PORT="$SSH_PORT" NPV_HTTPS_PORT="$HTTPS_PORT" \
        python3 -m unittest discover -v -s "$REPO/tests" -t "$REPO/tests" -p 'test_*.py' "$@" 2>&1 \
        || return $?
}

cmd_all() {
    cmd_start
    local rc=0
    { cmd_deploy && cmd_test "$@"; } || rc=$?
    if [[ "${KEEP_RUNNING:-0}" == 1 ]]; then
        log "leaving VM running (KEEP_RUNNING=1)"
    else
        cmd_stop
    fi
    return $rc
}

cmd_screenshots() {
    is_running && cmd_stop
    cmd_start
    local rc=0
    { cmd_deploy && NPV_VM_DIR="$VM_DIR" NPV_SSH_PORT="$SSH_PORT" NPV_HTTPS_PORT="$HTTPS_PORT" \
        python3 "$HERE/screenshots.py" "$REPO/docs/screenshots"; } || rc=$?
    cmd_stop
    return $rc
}

cmd_status() {
    if is_running; then
        echo "running (pid $(cat "$PIDFILE")), version $(version)"
        echo "  https://127.0.0.1:${HTTPS_PORT}   ssh -p ${SSH_PORT} root@127.0.0.1 (key $KEY)"
    else
        echo "stopped"
    fi
    ls -lh "$VM_DIR"/*.qcow2 2>/dev/null || true
}

cmd_destroy() {
    is_running && cmd_stop
    rm -f "$(run_img)" "$VM_DIR"/golden-*.qcow2 "$VM_DIR/creds.json"
    log "removed run and golden images (base images and downloads kept in $VM_DIR)"
}

case "${1:-}" in
    fetch)   shift; cmd_fetch "$@" ;;
    build)   cmd_build ;;
    start)   cmd_start ;;
    stop)    cmd_stop ;;
    deploy)  cmd_deploy ;;
    test)    shift; cmd_test "$@" ;;
    all)     shift; cmd_all "$@" ;;
    screenshots) cmd_screenshots ;;
    status)  cmd_status ;;
    ssh)     shift; if [[ $# -gt 0 ]]; then guest "$*"; else ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1; fi ;;
    console) exec "${CONSOLE[@]}" interactive ;;
    destroy) cmd_destroy ;;
    *) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac

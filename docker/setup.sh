#!/usr/bin/env bash
# setup.sh - make this container ready to drive traffic at the machine under test.
# Linux only: the aliases need the traffic machine's own LAN NIC, so the container is
# run with --network host on a Linux host.
#
#   ./setup.sh --egs egs                # check ssh, deploy the monitor
#   ./setup.sh --egs egs --dry-run      # show what would be deployed
#   ./setup.sh --egs egs --probe        # also GET every endpoint once (real traffic)
#   ./setup.sh --egs egs --verify-aliases
#       after aliases.py --create, open one TCP connection from the first alias to
#       --base-url to prove the LAN sends replies back to the alias addresses
#
# egs must be reachable over ssh with no password. If the ssh config has no Host
# entry for it, the script asks for host, user and identity file and writes one.
#
# Exit code: 0 when ssh is password-less and the monitor is deployed, 1 or 2 otherwise.

set -u

EGS="egs"
BASE_URL="http://192.168.0.186"
PROBE=0
DRY=0
VERIFY=0
# ssh reads its config from the container home; the running machine's ~/.ssh is
# mounted read-only at /ssh by the run command in README.md.
SSH_DIR="${SSH_DIR:-$HOME/.ssh}"
MOUNTED_SSH="${MOUNTED_SSH:-/ssh}"

while [ $# -gt 0 ]; do
    case "$1" in
        --egs)      EGS="$2"; shift 2 ;;
        --base-url) BASE_URL="$2"; shift 2 ;;
        --probe)    PROBE=1; shift ;;
        --verify-aliases) VERIFY=1; shift ;;
        --dry-run)  DRY=1; shift ;;
        *)          echo "unknown argument: $1"; exit 1 ;;
    esac
done

ok() { printf "  ok    %s\n" "$1"; }
bad() { printf "  FAIL  %s\n" "$1"; }

# ---------------------------------------------------------------- ssh identity
if [ ! -f "$SSH_DIR/config" ] && [ -f "$MOUNTED_SSH/config" ]; then
    mkdir -p "$SSH_DIR"
    cp "$MOUNTED_SSH/config" "$SSH_DIR/config"
    # Keys are mounted alongside the config, so an IdentityFile written with an
    # absolute host path does not exist here. Point it at the copied key instead.
    for key in "$MOUNTED_SSH"/*; do
        [ -f "$key" ] && cp "$key" "$SSH_DIR/$(basename "$key")"
    done
    sed -i -E 's|^(IdentityFile +)/[^ ]*/([^/ ]+)$|\1'"$SSH_DIR"'/\2|' "$SSH_DIR/config"
    ok "ssh config copied from $MOUNTED_SSH"
fi

if [ ! -f "$SSH_DIR/config" ] || ! grep -qiE "^Host[[:space:]].*\b${EGS}\b" "$SSH_DIR/config"; then
    printf "no Host %s entry in %s\n" "$EGS" "$SSH_DIR/config"
    if [ ! -t 0 ]; then
        printf "add it by hand, or run setup.sh in an interactive shell\n"
        exit 2
    fi
    printf "host name or ip of %s: " "$EGS"; read -r host
    printf "user on %s: " "$host"; read -r user
    printf "identity file (default %s/id_ed25519): " "$SSH_DIR"; read -r key
    key=${key:-$SSH_DIR/id_ed25519}
    mkdir -p "$SSH_DIR"
    {
        printf "Host %s\n" "$EGS"
        printf "HostName %s\n" "$host"
        printf "User %s\n" "$user"
        printf "IdentityFile %s\n" "$key"
    } >> "$SSH_DIR/config"
    ok "wrote Host %s to %s" "$EGS" "$SSH_DIR/config"
fi

if ssh -o BatchMode=yes -o ConnectTimeout=10 "$EGS" "echo ok" >/dev/null 2>&1; then
    ok "ssh $EGS needs no password"
else
    bad "ssh $EGS is not password-less"
    printf "run ssh-copy-id %s@<host> from the machine running this container, " \
           "then repeat setup.sh\n" "$EGS"
    exit 2
fi

# ---------------------------------------------------------------- tools
if k6 version >/dev/null 2>&1; then
    ok "k6 $(k6 version | head -1)"
else
    bad "k6 is not on PATH"
    exit 1
fi

if python3 traffic/tg.py --base-url "$BASE_URL" --endpoints traffic/endpoints.csv >/dev/null 2>&1; then
    ok "tg.py loaded traffic/endpoints.csv"
else
    bad "tg.py could not load traffic/endpoints.csv"
    exit 1
fi

# ---------------------------------------------------------------- deploy monitor
if python3 utilities/update_server.py --target "$EGS" $( [ $DRY = 1 ] && echo --dry-run ); then
    ok "monitor.py and manager/ deployed to $EGS:~/eg"
else
    bad "deploy to $EGS failed"
    exit 1
fi

# ---------------------------------------------------------------- aliases
if python3 aliases/aliases.py --check --list-file aliases/alias_list.txt; then
    ok "alias list readable"
else
    bad "alias check failed (the NIC is not shared with the container: run with --network host)"
    exit 1
fi

if [ $VERIFY = 1 ]; then
    first=$(head -1 aliases/alias_list.txt)
    if python3 alias_check.py "$first" "$BASE_URL"; then
        ok "server answered a connection sourced from $first"
    else
        bad "alias round trip failed"
        printf "the container NIC is not on the server's LAN. Run this image on the Linux traffic machine with --network host, and create the aliases first.\n"
        exit 1
    fi
fi

if [ $PROBE = 1 ]; then
    python3 traffic/tg.py --base-url "$BASE_URL" --probe
fi

exit 0

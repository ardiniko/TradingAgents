#!/usr/bin/env bash
# Install / remove the TradingAgents daily systemd user timer.
#   install-timer.sh [--dry-run | --uninstall | --print-next]
# Env: TA_SYSTEMD_USER_DIR overrides ~/.config/systemd/user (tests).
# Never enables lingering: that is an owner choice; we only report it.
set -euo pipefail

SERVICE=tradingagents-daily.service
TIMER=tradingagents-daily.timer

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo="$(cd "$here/.." && pwd)"
tpl="$here/systemd"
unit_dir="${TA_SYSTEMD_USER_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user}"

mode=install
case "${1:-}" in
    "") ;;
    --dry-run) mode=dry ;;
    --uninstall) mode=uninstall ;;
    --print-next) mode=next ;;
    -h | --help)
        sed -n '2,5p' "$0"
        exit 0
        ;;
    *)
        echo "unknown argument: $1" >&2
        exit 2
        ;;
esac

render() { # $1 = template file
    local content
    content="$(cat "$1")"
    content="${content//@REPO@/$repo}"
    content="${content//@UV@/$uv}"
    content="${content//@HOME@/$HOME}"
    printf '%s\n' "$content"
}

linger_note() {
    local who="${USER:-$(id -un)}" state=""
    if command -v loginctl >/dev/null 2>&1; then
        state="$(loginctl show-user "$who" -p Linger 2>/dev/null || true)"
    fi
    case "$state" in
        Linger=yes) echo "linger: yes (the timer fires even when you are logged out)" ;;
        Linger=no)
            echo "NOTE: linger is OFF for $who. The timer only fires while you are logged in."
            echo "      To fire when logged out, run (owner choice): loginctl enable-linger $who"
            ;;
        *) echo "linger: unknown (loginctl unavailable); check: loginctl show-user $who -p Linger" ;;
    esac
}

show_next() {
    systemctl --user list-timers "$TIMER" --no-pager || true
}

if [ "$mode" = uninstall ]; then
    systemctl --user disable --now "$TIMER" 2>/dev/null || true
    rm -f "$unit_dir/$SERVICE" "$unit_dir/$TIMER"
    systemctl --user daemon-reload
    echo "uninstalled $TIMER and $SERVICE from $unit_dir"
    exit 0
fi

if [ "$mode" = next ]; then
    show_next
    linger_note
    exit 0
fi

uv="$(command -v uv || true)"
if [ -z "$uv" ]; then
    echo "uv not found on PATH" >&2
    exit 1
fi

if [ "$mode" = dry ]; then
    echo "# --- $unit_dir/$SERVICE"
    render "$tpl/$SERVICE"
    echo
    echo "# --- $unit_dir/$TIMER"
    render "$tpl/$TIMER"
    linger_note
    exit 0
fi

mkdir -p "$unit_dir"
render "$tpl/$SERVICE" >"$unit_dir/$SERVICE"
render "$tpl/$TIMER" >"$unit_dir/$TIMER"
systemctl --user daemon-reload
systemctl --user enable --now "$TIMER"
echo "installed into $unit_dir"
show_next
linger_note

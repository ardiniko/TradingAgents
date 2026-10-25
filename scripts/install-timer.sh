#!/usr/bin/env bash
# Install / remove the TradingAgents daily systemd user timer.
#   install-timer.sh [--dry-run | --uninstall | --print-next] [--allow-no-env]
# Install refuses (exit 2) without <repo>/.env and <repo>/.venv; --allow-no-env is for tests only.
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
allow_no_env=0
for arg in "$@"; do
    case "$arg" in
        --dry-run) mode=dry ;;
        --uninstall) mode=uninstall ;;
        --print-next) mode=next ;;
        --allow-no-env) allow_no_env=1 ;; # tests only: skip the .env / .venv pre-flight
        -h | --help)
            sed -n '2,6p' "$0"
            exit 0
            ;;
        *)
            echo "unknown argument: $arg" >&2
            exit 2
            ;;
    esac
done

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

# Pre-flight: the unit runs `uv run --no-sync` against this checkout (a pinned release worktree).
if [ "$allow_no_env" -eq 0 ]; then
    if [ ! -f "$repo/.env" ]; then
        echo "refusing to install: $repo/.env is missing. Without it the fork is off and every ticker would record nothing." >&2
        exit 2
    fi
    if [ ! -d "$repo/.venv" ]; then
        echo "refusing to install: $repo/.venv is missing. Run 'uv sync --frozen' in $repo first (the unit uses --no-sync)." >&2
        exit 2
    fi
fi

mkdir -p "$unit_dir"
render "$tpl/$SERVICE" >"$unit_dir/$SERVICE"
render "$tpl/$TIMER" >"$unit_dir/$TIMER"
systemctl --user daemon-reload
systemctl --user enable --now "$TIMER"
echo "installed into $unit_dir"
show_next
linger_note

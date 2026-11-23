#!/usr/bin/env bash
#
# Start OArm Teleop automatically (systemd user service), for the two-site setup.
#
#   tools/install_service.sh robot                        # robot PC:    ./run.sh --remote
#   tools/install_service.sh operator ROBOT_HOST CODE     # operator PC: ./run.sh --operator ROBOT_HOST
#   tools/install_service.sh status | logs | remove
#
# Extra console options go after "--", e.g.  tools/install_service.sh robot -- --port 8200
#
# The service starts when you log in and restarts if it crashes. To start it at
# boot without logging in, run once:   sudo loginctl enable-linger "$USER"
#
# Run ./run.sh once by hand first: the first run creates .venv and (robot PC)
# builds the robot stack, which is easier to watch in a terminal.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
NAME="oarm-teleop"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT="$UNIT_DIR/$NAME.service"
ENV_FILE="${XDG_CONFIG_HOME:-$HOME/.config}/oarm_teleop/service.env"

say() { echo "[install_service] $*"; }
die() { say "$*" >&2; exit 1; }
usage() { sed -n '3,15p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

command -v systemctl >/dev/null || die "systemd is required."

role="${1:-}"; shift || true
case "$role" in
    status) exec systemctl --user status "$NAME" --no-pager ;;
    logs)   exec journalctl --user -u "$NAME" -f ;;
    remove)
        systemctl --user disable --now "$NAME" 2>/dev/null || true
        rm -f "$UNIT" "$ENV_FILE"
        systemctl --user daemon-reload
        say "Removed. (Your settings in ~/.config/oarm_teleop/config.json are kept.)"
        exit 0 ;;
    robot|operator) ;;
    -h|--help|"") usage 0 ;;
    *) usage 1 ;;
esac

args=()
if [[ "$role" == "operator" ]]; then
    [[ $# -ge 2 ]] || die "operator needs ROBOT_HOST and the pairing CODE (printed by the robot PC)."
    robot_host="$1"; code="$2"; shift 2
    [[ "$code" =~ ^[A-Za-z0-9_-]+$ ]] || die "That doesn't look like a pairing code (letters, digits, - and _ only)."
    args=(--operator "$robot_host")
    desc="OArm Teleop console (operator PC, robot at $robot_host)"
else
    # Exit (and retry) until Tailscale is up, rather than listen on every interface.
    args=(--remote --require-tunnel)
    desc="OArm Teleop console (robot PC)"
    [[ -f "$ROOT/robot/install/setup.bash" ]] || say "Note: robot/ is not built yet; run ./run.sh once first (or use Build in the page)."
fi
if [[ "${1:-}" == "--" ]]; then shift; args+=("$@"); fi
[[ -x "$ROOT/.venv/bin/python" ]] || say "Note: .venv does not exist yet; the first start installs packages (slow). Running ./run.sh once first is easier."

# The pairing code goes into a private env file, not the unit or the command line.
mkdir -p "$(dirname "$ENV_FILE")"
umask 077
: > "$ENV_FILE"
[[ "$role" == "operator" ]] && printf 'OARM_TELEOP_TOKEN=%s\n' "$code" >> "$ENV_FILE"
# Keep the ROS settings of this shell (a service doesn't read ~/.bashrc).
for v in ROS_DOMAIN_ID RMW_IMPLEMENTATION ROS_LOCALHOST_ONLY CYCLONEDDS_URI FASTRTPS_DEFAULT_PROFILES_FILE; do
    [[ -n "${!v:-}" ]] && printf '%s=%s\n' "$v" "${!v}" >> "$ENV_FILE"
done
chmod 600 "$ENV_FILE"
umask 022

quoted=""
for a in "${args[@]}"; do quoted+=" $(printf '%q' "$a")"; done

mkdir -p "$UNIT_DIR"
cat > "$UNIT" <<UNIT
[Unit]
Description=$desc
Documentation=file://$ROOT/README.md
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$ROOT
EnvironmentFile=-$ENV_FILE
Environment=PYTHONUNBUFFERED=1
ExecStart=$ROOT/run.sh$quoted
# Ctrl+C equivalent: the console closes its connections within 3 s.
KillSignal=SIGINT
TimeoutStopSec=20
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
UNIT

systemctl --user daemon-reload
systemctl --user enable --now "$NAME"
say "Installed $UNIT and started it."
say "  status: tools/install_service.sh status    logs: tools/install_service.sh logs"
if [[ "$role" == "robot" ]]; then
    say "  the pairing code is in the log, and in ~/.config/oarm_teleop/config.json (remote.token)."
else
    say "  open http://127.0.0.1:8100 on this PC."
fi
if ! loginctl show-user "$USER" -p Linger 2>/dev/null | grep -q "=yes"; then
    say "  to start at boot without logging in: sudo loginctl enable-linger $USER"
fi

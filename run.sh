#!/usr/bin/env bash
#
# OArm Teleop — start the web console.
#
#   ./run.sh                     # http://127.0.0.1:8100 (this machine only)
#   ./run.sh --host 0.0.0.0      # reachable from the LAN (tablet, remote HMI PC)
#   ./run.sh --port 8200
#   ./run.sh --remote                        # ROBOT PC, exoskeleton on another PC (over Tailscale)
#   ./run.sh --operator ROBOT --token CODE   # OPERATOR PC: exoskeleton here, robot at ROBOT
#
# Self-contained: Python packages live in ./.venv (created on first run), never in
# ~/.local or the system, so this cannot disturb lerobot / leLab or anything else.
# Only ROS 2 itself is shared (rclpy has to come from /opt/ros).

set -eo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV="$HERE/.venv"
ROS_DISTRO="${ROS_DISTRO:-humble}"
# The venv must use the Python that ROS 2 was built for (3.10 on Humble).
BASE_PY="${OARM_TELEOP_PYTHON:-/usr/bin/python3}"

log() { echo "[oarm_teleop] $*"; }

# Start from a clean ROS environment: drop overlays sourced elsewhere (e.g. other
# colcon workspaces in ~/.bashrc), then source only the base distro.
unset PYTHONPATH AMENT_PREFIX_PATH CMAKE_PREFIX_PATH COLCON_PREFIX_PATH ROS_PACKAGE_PATH
if [[ -f "/opt/ros/$ROS_DISTRO/setup.bash" ]]; then
    # shellcheck source=/dev/null
    source "/opt/ros/$ROS_DISTRO/setup.bash"
elif [[ " $* " != *" --operator"* ]]; then
    log "ROS 2 $ROS_DISTRO not found — the arm panel will be unavailable." >&2
fi

deps_ok() {
    "$VENV/bin/python" -c "import fastapi, uvicorn, serial, cv2, websockets, psutil, httpx, av" 2>/dev/null
}

if [[ ! -x "$VENV/bin/python" ]]; then
    log "First run: creating $VENV ..."
    "$BASE_PY" -m venv "$VENV"
fi
if ! deps_ok; then
    log "Installing Python packages into $VENV (one time) ..."
    "$VENV/bin/python" -m pip install --quiet --upgrade pip
    "$VENV/bin/python" -m pip install --quiet -r "$HERE/requirements.txt"
    deps_ok || { log "Package install failed — see the pip output above." >&2; exit 1; }
fi

OPERATOR="false"
for a in "$@"; do [[ "$a" == "--operator" || "$a" == --operator=* ]] && OPERATOR="true"; done

# The robot stack (OpenArm driver + exoskeleton nodes) lives in ./robot.
# Build its C++ parts once; the page can also rebuild it. An operator PC drives
# a robot elsewhere and needs neither ROS nor this build.
if [[ "$OPERATOR" == "false" && ! -f "$HERE/robot/install/setup.bash" ]]; then
    log "First run: building the robot stack (robot/build.sh) ..."
    if ! bash "$HERE/robot/build.sh"; then
        log "Robot stack build failed — the console will still start; use Build in the page to retry." >&2
    fi
fi

cd "$HERE"
exec "$VENV/bin/python" -m oarm_teleop "$@"

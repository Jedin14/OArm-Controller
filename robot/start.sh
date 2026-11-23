#!/usr/bin/env bash
#
# Start the OArm Teleop robot stack (the web console runs this for you).
#
#   ./start.sh --sim                       # fake hardware, safe
#   ./start.sh --real                      # OpenArm motors on can0 (right) / can1 (left)
#   ./start.sh --real --waveshare          # also configure CAN-FD on Waveshare USB-CAN-FD
#
# Options: --right-can IF --left-can IF --can-bitrate N --can-data-bitrate N
#          --ws-port N --gripper-scale F --joint-speed RAD_S --invert-left-j6-j7 --reverse-left-grip

set -eo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROS_DISTRO="${ROS_DISTRO:-humble}"

MODE="sim"; WAVESHARE="false"; RIGHT_CAN="can0"; LEFT_CAN="can1"
CAN_BITRATE="1000000"; CAN_DATA_BITRATE="5000000"; WS_PORT="19191"; GRIPPER_SCALE="0.05"
LEFT_MULT="[1.0,1.0,1.0,1.0,1.0,1.0,1.0]"; RIGHT_MULT="[1.0,1.0,1.0,1.0,1.0,1.0,1.0]"
LEFT_REV="false"; RIGHT_REV="false"; JOINT_SPEED="1.8"

log() { echo "[start] $*"; }
err() { echo "[start] ERROR: $*" >&2; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --sim) MODE="sim" ;;
        --real|--can) MODE="real" ;;
        --waveshare) WAVESHARE="true" ;;
        --right-can) RIGHT_CAN="${2:?}"; shift ;;
        --left-can) LEFT_CAN="${2:?}"; shift ;;
        --can-bitrate) CAN_BITRATE="${2:?}"; shift ;;
        --can-data-bitrate) CAN_DATA_BITRATE="${2:?}"; shift ;;
        --ws-port) WS_PORT="${2:?}"; shift ;;
        --gripper-scale) GRIPPER_SCALE="${2:?}"; shift ;;
        --joint-speed) JOINT_SPEED="${2:?}"; shift ;;
        --invert-left-j6-j7) LEFT_MULT="[1.0,1.0,1.0,1.0,1.0,-1.0,-1.0]" ;;
        --reverse-left-grip) LEFT_REV="true" ;;
        *) err "Unknown option: $1"; exit 2 ;;
    esac
    shift
done

if [[ ! -f "$HERE/install/setup.bash" ]]; then
    err "Robot stack not built. Run: $HERE/build.sh  (or click Build in the web console)"
    exit 1
fi

# Only the base ROS install and this folder's build — no other workspaces.
unset PYTHONPATH AMENT_PREFIX_PATH CMAKE_PREFIX_PATH COLCON_PREFIX_PATH ROS_PACKAGE_PATH
set +u
# shellcheck source=/dev/null
source "/opt/ros/$ROS_DISTRO/setup.bash"
# shellcheck source=/dev/null
source "$HERE/install/setup.bash"

privileged() {
    if [[ "${EUID:-$(id -u)}" -eq 0 ]]; then "$@"; return $?; fi
    sudo -n "$@" 2>/dev/null
}

check_can() {
    local ifc="$1"
    if ! ip link show "$ifc" >/dev/null 2>&1; then
        err "CAN interface '$ifc' does not exist. Plug in the USB-CAN adapter (and load its driver)."
        return 1
    fi
    if [[ "$WAVESHARE" == "true" ]]; then
        if privileged ip link set "$ifc" down \
            && privileged ip link set "$ifc" type can bitrate "$CAN_BITRATE" dbitrate "$CAN_DATA_BITRATE" fd on \
            && privileged ip link set "$ifc" up; then
            log "$ifc configured: CAN-FD $CAN_BITRATE / $CAN_DATA_BITRATE"
        else
            err "Could not configure $ifc (needs passwordless sudo). Run:"
            err "  sudo ip link set $ifc down"
            err "  sudo ip link set $ifc type can bitrate $CAN_BITRATE dbitrate $CAN_DATA_BITRATE fd on"
            err "  sudo ip link set $ifc up"
            return 1
        fi
    fi
    if [[ "$(ip -br link show "$ifc" | awk '{print $2}')" != "UP" ]]; then
        if ! privileged ip link set "$ifc" up; then
            err "$ifc is down. Run: sudo ip link set $ifc type can bitrate $CAN_BITRATE dbitrate $CAN_DATA_BITRATE fd on && sudo ip link set $ifc up"
            return 1
        fi
    fi
    if ! ip -details link show "$ifc" | grep -q " fd on\|<FD>\|FD"; then
        err "$ifc is up but not in CAN-FD mode; the OpenArm driver uses CAN-FD."
        return 1
    fi
    log "$ifc ready"
}

if [[ "$MODE" == "real" ]]; then
    log "REAL HARDWARE — right arm $RIGHT_CAN, left arm $LEFT_CAN"
    check_can "$RIGHT_CAN"
    check_can "$LEFT_CAN"
else
    log "Simulation (fake hardware)"
fi
log "Exoskeleton data on ws://127.0.0.1:$WS_PORT"

exec ros2 launch "$HERE/teleop.launch.py" \
    mode:="$MODE" right_can:="$RIGHT_CAN" left_can:="$LEFT_CAN" can_fd:=true \
    ws_port:="$WS_PORT" gripper_scale:="$GRIPPER_SCALE" joint_speed:="$JOINT_SPEED" \
    left_multipliers:="$LEFT_MULT" right_multipliers:="$RIGHT_MULT" \
    left_gripper_reverse:="$LEFT_REV" right_gripper_reverse:="$RIGHT_REV"

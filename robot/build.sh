#!/usr/bin/env bash
#
# Build the OArm Teleop robot stack (one time, ~1–3 min): the OpenArm CAN library,
# the ros2_control hardware plugin and the robot description. Output: ./install.
# The exoskeleton nodes are plain Python and need no build.

set -eo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROS_DISTRO="${ROS_DISTRO:-humble}"
cd "$HERE"

# Build against the base ROS install only, never against other workspaces.
unset PYTHONPATH AMENT_PREFIX_PATH CMAKE_PREFIX_PATH COLCON_PREFIX_PATH ROS_PACKAGE_PATH
# shellcheck source=/dev/null
source "/opt/ros/$ROS_DISTRO/setup.bash"

if ! command -v colcon >/dev/null 2>&1; then
    echo "colcon not found. Install it with: sudo apt install python3-colcon-common-extensions" >&2
    exit 1
fi

ARGS=(--base-paths src --event-handlers console_cohesion+ --cmake-args -DCMAKE_BUILD_TYPE=Release)

# openarm_hardware does find_package(OpenArmCAN) without declaring it in its
# package.xml, so colcon cannot order them: build the CAN library first.
echo "[build] 1/2 openarm_can"
colcon build --packages-select openarm_can "${ARGS[@]}"
# shellcheck source=/dev/null
source "$HERE/install/setup.bash"

echo "[build] 2/2 openarm_hardware, openarm_description"
colcon build --packages-skip openarm_can "${ARGS[@]}"

echo "[build] Robot stack built: $HERE/install"

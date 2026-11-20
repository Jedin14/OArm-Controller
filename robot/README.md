# Robot stack

Only what teleoperation needs, taken from
[OArm-Exoskeleton v3.0](https://github.com/Jedin14/OArm-Exoskeleton/tree/v3.0).
The web console builds, starts and stops it; you don't need that repo checked out.

```
exoskeleton data from the console (ws://127.0.0.1:19191)
  → websocket_teleoperator   /exo/joint_command          switch gate, trigger → gripper
  → exo_retargeting_node     /<side>_arm/joint_command   exo angles → OArm joints
  → exoskeleton_bridge_node  /<side>_forward_position_controller/commands
                             smoothing, slew limits, boot homing, Hold/Home, gripper torque cap
  → ros2_control             OpenArm v10 bimanual over CAN-FD (or fake hardware)
```

| Path | From v3.0 | Notes |
|---|---|---|
| `src/openarm_can/` | `src/openarm_can` | CAN-FD motor library (Apache-2.0). Dev and Python tooling left out. |
| `src/openarm_hardware/` | `src/openarm_ros2/openarm_hardware` | ros2_control plugin (Apache-2.0). Unchanged. |
| `src/openarm_description/` | `src/openarm_description` | URDF + kinematics config only (Apache-2.0). Meshes, RViz and launch files left out; `CMakeLists.txt` installs `urdf/` and `config/`. |
| `config/openarm_v10_bimanual_controllers.yaml` | `openarm_bringup/config/v10_controllers/` | Controller setup. Unchanged. |
| `nodes/qnbot_teleoperator/` | `src/qnbot_teleoperator/qnbot_teleoperator` | The three nodes + protocol parser. Code unchanged. |
| `nodes/config/retargeting_oarm7dof.yaml` | `qnbot_teleoperator/config` | Unchanged. |
| `nodes/oarm7dof_direct_io.py` | repo root | Passive CAN reader behind the gripper torque cap. |
| `config/teleop_params.yaml` | — | The nodes' parameters, copied from the v3.0 launch-file defaults. |
| `teleop.launch.py`, `start.sh`, `build.sh` | — | Replace `oarm7dof_teleop.sh`: no RViz, no leLab, no camera bridge. |

Left out: leLab and everything for datasets, training and policy rollout,
`ros2_lelab_bridge`, the ROS camera bridge (cameras go straight through the console),
RViz, calibration scripts and the safety watchdog.

## Differences from v3.0

- The retargeting node gets `robot_type: oarm7dof`. In v3.0 the launcher passed
  `7DOF-OArm`, which looks for `retargeting_7DOF-OArm.yaml`, a file that doesn't
  exist, so the node stopped at startup.
- The exoskeleton nodes run as plain Python from `nodes/` instead of being installed
  with colcon. That avoids the broken console-script / dist-info problem the old
  launcher had to patch around.
- The teleop receiver listens on `127.0.0.1` only (v3.0: `0.0.0.0`), because only
  the console on this machine connects to it.
- The bridge starts once the arm controllers are active, rather than after a fixed delay.

## By hand

```bash
./build.sh                       # one time, ~10 s (run.sh does this on first start)
./start.sh --sim                 # fake hardware
./start.sh --real                # motors on can0 (right) / can1 (left)
./start.sh --real --waveshare    # also configure CAN-FD (needs passwordless sudo)
```

Then send exoskeleton data with the console's **Start teleop**. `./start.sh --help`
lists the other options, which match the console's launch options.

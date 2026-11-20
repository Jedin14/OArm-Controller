# OArm Teleop

A web console for teleoperating the bimanual 7DOF-OArm with the Qnbot exoskeleton.
It is self-contained: it bundles the parts of
[OArm-Exoskeleton v3.0](https://github.com/Jedin14/OArm-Exoskeleton/tree/v3.0) that teleop
needs (the OpenArm driver and the three exoskeleton nodes, in `robot/`) and gives the operator
one screen for the whole session: cameras, exoskeleton link, a live 3D model, arm state and the
robot stack. No Qnbot HMI app, no RViz, and no checkout of the recording repo are needed.

- **Exoskeleton forwarding built in.** The console reads the exoskeleton over USB itself and
  sends the teleop node exactly what the Qnbot HMI app would, so the HMI app isn't needed.
- **One Start / Stop for the robot.** All exoskeleton data passes a single gate. Stop works
  from the toolbar, **Space** or **Esc**, and the arms hold their last pose.
- **Live 3D model, like RViz.** The exoskeleton, driven by the USB data, beside the bimanual
  OArm, driven by `/joint_states`, with a translucent blue *target* arm showing the commanded
  pose. Joint angles for both exo arms, L/R tags, orbit / zoom / pan, light and dark.
- **Cameras.** Add USB, RealSense or RTSP/HTTP cameras, with live tiles and full screen.
- **Robot stack built in.** Start the OpenArm driver and the exoskeleton nodes in sim or real
  mode, watch each node, read its logs and see CAN bus status. See `robot/README.md`.
- **Arm panel.** Measured vs commanded joint positions per arm, Follow / Hold per arm, and
  Home both.

## Requirements

- Ubuntu 22.04 with ROS 2 Humble (the same machine that runs the OArm stack)
- `colcon` (`sudo apt install python3-colcon-common-extensions`) and the ROS 2 control
  packages (`ros-humble-ros2-control`, `ros-humble-ros2-controllers`), for the one-time
  build of the robot stack
- Nothing else. `./run.sh` creates its own virtual environment in `.venv/` on first run and
  installs its packages there. It never touches `~/.local` or the system Python, so it
  can't conflict with lerobot, leLab or other tools. Only ROS 2 is shared, because rclpy
  comes from `/opt/ros/humble`.

`v4l2-ctl` (package `v4l-utils`) is optional. It lets the camera picker show pixel formats.

## Run

```bash
./run.sh                    # http://127.0.0.1:8100
./run.sh --host 0.0.0.0     # reachable from the LAN (e.g. a tablet)
```

On the first run, `run.sh` also builds the robot stack in `robot/` (about 10 seconds). If that
fails, the console still starts, and the Pipeline card has a **Build** button to retry, with the
output in Logs.

Settings are saved to `~/.config/oarm_teleop/config.json`.

> **LAN mode has no login.** Anyone who can reach the port can drive the robot.
> Use `--host 0.0.0.0` only on a trusted network.

## Operator workflow

1. **Pipeline → Simulation or Real hardware → Start pipeline.** This starts the bundled robot
   stack with the launch options (CAN interfaces, Waveshare CAN-FD, gripper scale, …). The four
   nodes turn green within a few seconds. The bridge then homes both arms (3 s) and switches
   to following.
2. **Exoskeleton → Connect.** Auto-detect finds the Qnbot controller (USB `0483:5740`); the
   console also connects by itself at startup when it's plugged in. The card shows the
   incoming rate, both handle switches and the triggers, and the Live model moves with you.
3. Put on the suit and take your starting pose. Push **both handle switches up**: the teleop
   node only passes motion while both are up.
4. **Start teleop** (top right). The arms blend to your pose over about 3 s, then follow.
5. **Stop** with the red button, **Space** or **Esc**. To finish, use **Home both**, then
   **Home & stop** for the pipeline.

Don't run the Qnbot HMI app at the same time: it would try to open the same USB port.

## Vacuum on the left arm

**Arms → Left → Tool → Vacuum** switches the left arm to the vacuum rod (as in
[OArm-Cumotion `beast`](https://github.com/Jedin14/OArm-Cumotion/tree/beast), `robot/openarm.urdf`).

- **While teleop is live, the left trigger runs the pump:** squeeze = suction, release = let
  go. Only a squeeze or a release changes it, so starting teleop with a box on the cup and the
  trigger relaxed does not drop the box. When teleop stops, the pump stays as it is.
- The left gripper holds still: the left trigger sent to the robot is pinned to "released".
- **Turn on / Turn off** on the card switches the pump by hand at any time. Switching back
  to the gripper asks first if the pump is on.
- **How it reaches the pump.** If OArm-Cumotion's `app/vacuum_bridge.py` is running (it listens
  on `/beast_arm/vacuum`), the console publishes there, using the same latched `std_msgs/Bool`
  as the pick stack. Otherwise it drives the ESP32 itself over USB serial with the same protocol
  (`1`/`0` at 115200 baud, resent every second). The port is auto-detected (`303a:1001`).
- The 3D model shows the rod: link 7 and the hand become 30 mm grey cylinders (150.1 mm +
  118.15 mm), with the hand mounted 50 mm further out and no fingers.

## Live model

The exoskeleton and the OArm are drawn side by side, facing you as in the OpenArm RViz
view, so left and right are mirrored. The **L**/**R** tags follow each hand.

- The **exoskeleton** moves with the raw joint angles from USB (the same radians the teleop
  node publishes on `/exo/joint_command`), with the numbers in the corner.
- The **OArm** moves with `/joint_states`, grippers included. **Target** toggles a
  translucent blue arm at the commanded pose (`/<side>_arm/joint_command`). If it pulls
  away from the solid arm, the robot is lagging or blocked.
- Drag to orbit, scroll to zoom, right-drag to pan. The circular-arrow button resets both
  views. A view only redraws when something moves.

The models in `web/models/` are generated by `tools/build_models.py` from the OpenArm and
exoskeleton URDFs, with the meshes simplified to about 6 MB in total. See
`web/models/README.md` for sources and licences. three.js r169 is bundled in `web/vendor/`,
so the page works offline.

## What Stop does, and what it doesn't

Stop closes the WebSocket to `websocket_teleoperator`, the same thing the HMI's STOP does. The
node stops publishing and the bridge holds the last commanded pose. **It is not an E-stop.**
Motors stay powered. Keep the hardware E-stop within reach.

The console also stops forwarding by itself, and does not reconnect, when:

- the teleop node's socket drops or its port stops listening (pipeline crashed or restarted)
- you disconnect the exoskeleton or stop the pipeline

**Hold** (per arm) sends `toggle_<side>_home` to the bridge: that arm moves to home and stays
there while the other arm keeps following. **Home both** sends `home_all`. These are the
`/exo/ui_command` messages the bridge already understands.

**Home & stop** (real mode) homes the arms, waits 3 s, then stops the robot stack. **Stop now**
stops it without homing. On real hardware the arms can drop when the motors are
disabled, so support them first.

## Cameras

**Add camera** lists the V4L2 devices on the machine. For each one it shows the stable
`/dev/v4l/by-path/…` alias, the pixel formats, whether another program holds it, and the
cameras already set up in leLab (`~/.config/lelab/ros_camera_mappings.json`). You can also
enter `rtsp://`, `http(s)://`, `udp://` or `tcp://` stream URLs.

- Prefer **by-path** sources. Two Xitech cameras share a serial number, so the USB port is
  their only stable identity (see `camera.md` in the OArm repo).
- **A V4L2 camera can only be opened by one program at a time.** If leLab recording, the ROS
  camera bridge (`--ros-camera`) or `deploy_act_policy.py` holds a camera, the tile says which
  program has it. Turn the tile off with its power button to release it.
- For RealSense, use the **colour** node (YUYV, up to 1280×800). Depth nodes (Z16) can't be
  shown as video, so the picker disables them; a camera already set to one shows **Use colour
  stream** on its tile. The GREY/Y8I node is infrared. The resolution list only offers sizes
  the chosen camera supports.
- **Anti-flicker** (camera settings) sets the camera's power-line frequency so mains lighting
  doesn't flicker or band in the image: 50 Hz (India, Europe; the default here, from the
  timezone) or 60 Hz (Americas).
- Double-click a tile for full screen. **Focus** layout shows one large view plus a strip.
- Each camera is also available as plain MJPEG at `/api/cameras/<id>/mjpeg`, for VLC or a
  second screen.

## How it fits together

```
 Qnbot exoskeleton ──USB CDC──▶ ┌───────────────────────────────┐   JSON frames (HMI envelope)
                                │ OArm Teleop (:8100)           │
                                │  ExoHub ──[ Start/Stop gate ]─┼──────────────▶ websocket_teleoperator (:19191)
 Browser ◀── /ws state 30 Hz ───┤  RosLink (rclpy)              │◀── /joint_states, /<side>_arm/joint_command
   (3D model, cameras, cards)   │  CameraManager (OpenCV)       │──▶ /exo/ui_command (Hold / Home)
         ◀── /ws/camera/<id> ───┤  Pipeline ── robot/start.sh → teleop.launch.py
                                └───────────────────────────────┘
```

The USB reader re-creates the HMI's framing: packets of 51, 91 or 131 bytes, `0xAA …
XOR … 0x55`, at 2 Mbaud CDC. It sends the same JSON envelope the HMI sends, so nothing in the
v3.0 stack changes. If the link stalls, the gate drops the oldest frames rather than queueing
them, so a slow link can't build up latency.

| Path | Contents |
|---|---|
| `oarm_teleop/exo.py` | frame sync and parser, serial reader, the gate |
| `oarm_teleop/pipeline.py` | builds / starts / stops `robot/`, node health, per-node logs |
| `robot/` | the bundled robot stack: OpenArm driver + exoskeleton nodes (see `robot/README.md`) |
| `oarm_teleop/ros_link.py` | robot state in, `/exo/ui_command` out |
| `oarm_teleop/cameras.py` | discovery, capture threads, JPEG fan-out |
| `oarm_teleop/server.py` | FastAPI routes and WebSockets |
| `web/` | the UI (plain HTML / CSS / JS, no build step); `web/viewer.js` is the 3D view |
| `web/models/` | generated 3D model pack (GLB meshes + kinematic JSON) |
| `tools/build_models.py` | regenerates `web/models/` from URDF + meshes (developer tool) |

## Tests

```bash
env -u PYTHONPATH .venv/bin/python -m pytest
```

## Troubleshooting

| Symptom | Fix |
|---|---|
| Robot shows "No ROS" | Start with `./run.sh` so ROS 2 is sourced, and use the same `ROS_DOMAIN_ID` as the pipeline. |
| Broken or half-finished `.venv` | `rm -rf .venv && ./run.sh` rebuilds it. |
| "/dev/ttyACM… is busy" | Another program has the port open, often the Qnbot HMI app or a second console. Close it. |
| Live model shows "3D view unavailable" | The browser has WebGL turned off. Enable hardware acceleration in its settings. |
| Exo connected but 0 Hz | Power on the exoskeleton controller. Check the USB cable. |
| Start teleop: "Teleop node not reachable" | Start the pipeline first. The WebSocket port (default 19191) must match the launch options. |
| Camera "busy" | Another program holds it (shown on the tile). Close that program, or turn off `--ros-camera`. |
| No permission for `/dev/video*` or `/dev/ttyACM*` | `sudo usermod -aG video,dialout $USER`, then log in again. |
| Real-mode CAN errors | The CAN chips on the Pipeline card show each interface's state. See the CAN section of the OArm README. |

---

[github.com/Jedin14](https://github.com/Jedin14)

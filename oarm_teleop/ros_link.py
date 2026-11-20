"""In-process ROS 2 link: robot state in, /exo/ui_command out.

Runs only when rclpy is importable (start via run.sh, which sources ROS 2). Without
it the console still works; the arm panel just shows "ROS 2 not available".
"""

from __future__ import annotations

import json
import logging
import threading
import time

from .exo import Rate

log = logging.getLogger("oarm_teleop.ros")

SIDES = ("left", "right")
ARM_JOINTS = {s: [f"openarm_{s}_joint{i}" for i in range(1, 8)] for s in SIDES}
FINGER = {s: f"openarm_{s}_finger_joint1" for s in SIDES}


class RosLink:
    def __init__(self) -> None:
        self.available = False
        self.error = ""
        self._lock = threading.Lock()
        self._node = None
        self._exec = None
        self._thread: threading.Thread | None = None
        self._pub = None
        self.js_rate = Rate()
        self.cmd_rate = {s: Rate() for s in SIDES}
        self.pos: dict[str, float] = {}
        self.eff: dict[str, float] = {}
        self.cmd: dict[str, list[float]] = {s: [] for s in SIDES}
        self.last_js = 0.0
        self.last_cmd = {s: 0.0 for s in SIDES}
        # Lock state is not published by the bridge, so this is what we last asked for.
        self.locked: dict[str, bool | None] = {s: None for s in SIDES}

    def start(self) -> None:
        try:
            import rclpy
            from rclpy.executors import SingleThreadedExecutor
            from rclpy.qos import DurabilityPolicy, QoSProfile, ReliabilityPolicy
            from sensor_msgs.msg import JointState
            from std_msgs.msg import Bool, String
        except Exception as e:  # ROS not sourced
            self.error = f"rclpy unavailable ({type(e).__name__}). Start with ./run.sh so ROS 2 is sourced."
            log.warning(self.error)
            return
        try:
            try:
                from rclpy.signals import SignalHandlerOptions
                rclpy.init(args=None, signal_handler_options=SignalHandlerOptions.NO)
            except (ImportError, TypeError):
                rclpy.init(args=None)
            node = rclpy.create_node("oarm_teleop_ui")
            node.create_subscription(JointState, "/joint_states", self._on_js, 10)
            node.create_subscription(JointState, "/left_arm/joint_command",
                                     lambda m: self._on_cmd("left", m), 10)
            node.create_subscription(JointState, "/right_arm/joint_command",
                                     lambda m: self._on_cmd("right", m), 10)
            qos = QoSProfile(depth=10, reliability=ReliabilityPolicy.RELIABLE,
                             durability=DurabilityPolicy.VOLATILE)
            self._pub = node.create_publisher(String, "/exo/ui_command", qos)
            self._String = String
            # Same topic and QoS as the OArm-Cumotion pick stack: latched Bool,
            # consumed by app/vacuum_bridge.py when that is running.
            latched = QoSProfile(depth=1, reliability=ReliabilityPolicy.RELIABLE,
                                 durability=DurabilityPolicy.TRANSIENT_LOCAL)
            self._vac_pub = node.create_publisher(Bool, "/beast_arm/vacuum", latched)
            self._Bool = Bool
            ex = SingleThreadedExecutor()
            ex.add_node(node)
            self._node, self._exec = node, ex
            self._thread = threading.Thread(target=self._spin, daemon=True, name="ros-spin")
            self._thread.start()
            self.available = True
        except Exception as e:
            self.error = f"ROS 2 init failed: {e}"
            log.exception("ROS init failed")

    def _spin(self) -> None:
        try:
            self._exec.spin()
        except Exception:
            log.exception("ROS executor stopped")

    def _on_js(self, msg) -> None:
        with self._lock:
            for i, name in enumerate(msg.name):
                if i < len(msg.position):
                    self.pos[name] = float(msg.position[i])
                if i < len(msg.effort):
                    self.eff[name] = float(msg.effort[i])
            self.last_js = time.monotonic()
        self.js_rate.hit()

    def _on_cmd(self, side: str, msg) -> None:
        with self._lock:
            self.cmd[side] = [float(v) for v in msg.position[:8]]
            self.last_cmd[side] = time.monotonic()
        self.cmd_rate[side].hit()

    # ------------------------------------------------------------------ #

    def vacuum_listeners(self) -> int:
        """How many nodes (e.g. vacuum_bridge.py) listen on /beast_arm/vacuum."""
        try:
            return self._vac_pub.get_subscription_count() if self.available else 0
        except Exception:
            return 0

    def publish_vacuum(self, on: bool) -> None:
        msg = self._Bool()
        msg.data = bool(on)
        self._vac_pub.publish(msg)

    def bridge_subscribed(self) -> bool:
        return bool(self._pub and self._pub.get_subscription_count() > 0)

    def send_ui_command(self, cmd: dict, repeats: int = 3) -> int:
        if not self.available or self._pub is None:
            raise RuntimeError(self.error or "ROS 2 link is not running.")
        subs = self._pub.get_subscription_count()
        if subs == 0:
            raise RuntimeError("No node is listening on /exo/ui_command — is the exoskeleton bridge running?")
        msg = self._String()
        msg.data = json.dumps(cmd)
        for _ in range(repeats):  # VOLATILE topic; repeats mirror leLab's publisher
            self._pub.publish(msg)
        return subs

    def set_lock(self, side: str, locked: bool) -> None:
        if side not in SIDES:
            raise ValueError("side must be left or right")
        self.send_ui_command({"action": f"toggle_{side}_home", "value": bool(locked)})
        self.locked[side] = bool(locked)

    def home_all(self) -> None:
        self.send_ui_command({"action": "home_all"})
        self.locked = {s: True for s in SIDES}

    def reset_lock_state(self, value: bool | None) -> None:
        self.locked = {s: value for s in SIDES}

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            arms = {}
            for s in SIDES:
                cmd = self.cmd[s]
                arms[s] = {
                    "pos": [round(self.pos[j], 4) if j in self.pos else None for j in ARM_JOINTS[s]],
                    "grip": round(self.pos[FINGER[s]], 4) if FINGER[s] in self.pos else None,
                    "cmd": [round(v, 4) for v in cmd[:7]] if cmd and now - self.last_cmd[s] < 0.5 else None,
                    "cmd_hz": self.cmd_rate[s].hz,
                    "locked": self.locked[s],
                }
            fresh = self.last_js and (now - self.last_js) < 0.5
        return {
            "available": self.available,
            "error": self.error,
            "js_hz": self.js_rate.hz,
            "streaming": bool(fresh),
            "bridge_listening": self.bridge_subscribed() if self.available else False,
            "arms": arms,
        }

    def shutdown(self) -> None:
        if not self.available:
            return
        try:
            import rclpy
            self._exec.shutdown()
            self._node.destroy_node()
            rclpy.try_shutdown()
        except Exception:
            pass

"""Persistent settings, stored at ~/.config/oarm_teleop/config.json."""

from __future__ import annotations

import copy
import json
import os
import threading
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("OARM_TELEOP_CONFIG_DIR", Path.home() / ".config" / "oarm_teleop"))
CONFIG_PATH = CONFIG_DIR / "config.json"


def _defaults() -> dict[str, Any]:
    return {
        "exo": {
            "port": "auto",           # serial device, or "auto" to pick the Qnbot exoskeleton
            "baud": 2000000,          # same as the HMI; ignored by USB CDC but kept for parity
            "target": "",             # teleop WebSocket; empty = ws://127.0.0.1:<launch.ws_port>
        },
        "launch": {
            "mode": "sim",            # "sim" or "real"
            "waveshare": False,
            "right_can": "can0",
            "left_can": "can1",
            "can_bitrate": 1000000,
            "can_data_bitrate": 5000000,
            "gripper_scale": 0.05,
            "invert_left_j6_j7": False,
            "reverse_left_grip": False,
            "ws_port": 19191,
            "joint_speed": 1.8,       # bridge slew limit, rad/s (capped at 1.0 when operated remotely)
        },
        "robot": {
            "left_tool": "gripper",   # "gripper" or "vacuum" (rod + suction cup, ESP32 relay)
        },
        "vacuum": {
            "port": "auto",           # the ESP32's serial port, or "auto" (USB 303a:1001)
        },
        "cameras": [],
    }


OBSOLETE_LAUNCH_KEYS = ("delay", "lelab", "ros_camera", "clean_start")


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


class Config:
    """Thread-safe settings with atomic save."""

    def __init__(self, path: Path = CONFIG_PATH):
        self.path = path
        self._lock = threading.RLock()
        self.data = _defaults()
        if path.is_file():
            try:
                self.data = _merge(self.data, json.loads(path.read_text()))
            except Exception:
                pass
        # Settings from earlier versions that no longer mean anything.
        for k in ("hmi", "workspace"):
            self.data.pop(k, None)
        self.data["exo"].pop("source", None)
        for k in OBSOLETE_LAUNCH_KEYS:
            self.data["launch"].pop(k, None)

    def get(self, *keys: str, default: Any = None) -> Any:
        with self._lock:
            node: Any = self.data
            for k in keys:
                if not isinstance(node, dict) or k not in node:
                    return default
                node = node[k]
            return copy.deepcopy(node)

    def update(self, patch: dict) -> dict:
        with self._lock:
            self.data = _merge(self.data, patch)
            self.save()
            return copy.deepcopy(self.data)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self.data[key] = value
            self.save()

    def save(self) -> None:
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(self.data, indent=2))
            os.replace(tmp, self.path)

    def teleop_target(self) -> str:
        with self._lock:
            t = (self.data["exo"].get("target") or "").strip()
            return t or f"ws://127.0.0.1:{int(self.data['launch']['ws_port'])}"

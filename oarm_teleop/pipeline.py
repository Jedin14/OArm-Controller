"""Build / start / stop the bundled robot stack (robot/) and report its health.

The stack is "ours" when its processes come from this folder (their command lines
contain ROBOT_DIR). Ours can always be stopped from the page — including one left
running by an earlier console session, which is adopted on sight. Processes from
any other workspace (e.g. another ros2_control on the same robot) are reported
and block Start, but are never touched.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable

import psutil

from .procs import tcp_listening_ports

ROBOT_DIR = Path(__file__).resolve().parent.parent / "robot"
RUN_DIR = ROBOT_DIR / "run"
STACK_LOG = RUN_DIR / "stack.log"
BUILD_LOG = RUN_DIR / "build.log"
LAUNCH_FILE = str(ROBOT_DIR / "teleop.launch.py")

# (key, label, process patterns, log-line prefixes)
COMPONENTS = [
    ("websocket", "Teleop receiver", ["websocket_teleoperator"], ["[websocket_teleoperator"]),
    ("retargeting", "Exo retargeting", ["exo_retargeting_node"], ["[exo_retargeting_node"]),
    ("control", "ros2_control", ["ros2_control_node"], ["[ros2_control_node", "[spawner", "[robot_state_publisher"]),
    ("bridge", "Exoskeleton bridge", ["exoskeleton_bridge_node"], ["[exoskeleton_bridge_node"]),
]
CORE = {c[0] for c in COMPONENTS}
IFACE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,15}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def build_args(o: dict) -> list[str]:
    """Translate launch options into robot/start.sh flags (validated, no shell)."""
    args = ["--real" if o.get("mode") == "real" else "--sim"]
    if o.get("waveshare"):
        args.append("--waveshare")
    for key, flag in (("right_can", "--right-can"), ("left_can", "--left-can")):
        v = str(o.get(key) or "")
        if not IFACE_RE.match(v):
            raise ValueError(f"Invalid CAN interface name: {v!r}")
        args += [flag, v]
    for key, flag, typ in (("can_bitrate", "--can-bitrate", int), ("can_data_bitrate", "--can-data-bitrate", int),
                           ("gripper_scale", "--gripper-scale", float), ("ws_port", "--ws-port", int)):
        try:
            v = typ(o.get(key))
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid value for {key}: {o.get(key)!r}") from e
        if v < 0 or (key == "ws_port" and not 1024 <= v <= 65535):
            raise ValueError(f"Out-of-range value for {key}: {v}")
        args += [flag, str(v)]
    if o.get("joint_speed") is not None:
        try:
            js = float(o["joint_speed"])
        except (TypeError, ValueError) as e:
            raise ValueError(f"Invalid joint speed: {o['joint_speed']!r}") from e
        if not 0.1 <= js <= 3.0:
            raise ValueError("Joint speed must be 0.1–3.0 rad/s.")
        args += ["--joint-speed", f"{js:.2f}"]   # always a float: the bridge declares a double
    if o.get("invert_left_j6_j7"):
        args.append("--invert-left-j6-j7")
    if o.get("reverse_left_grip"):
        args.append("--reverse-left-grip")
    return args


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _workspace_of(cmd: str) -> str:
    m = re.search(r"/workspaces/([^/ ]+)", cmd) or re.search(r"/home/[^/ ]+/([^/ ]+)/", cmd)
    return m.group(1) if m else "another workspace"


def _scan() -> list[tuple[int, str, float]]:
    out = []
    for p in psutil.process_iter(["pid", "cmdline", "create_time"]):
        try:
            argv = p.info["cmdline"] or []
            if argv and p.info["pid"] != os.getpid():
                out.append((p.info["pid"], argv, p.info["create_time"]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def _program(argv: list[str]) -> str:
    """argv[0], plus argv[1] for interpreters — so a shell that merely mentions a
    name is never mistaken for that program."""
    prog = argv[0]
    if os.path.basename(prog).startswith(("python", "bash", "sh")) and len(argv) > 1:
        prog = f"{prog} {argv[1]}"
    return prog


class Pipeline:
    def __init__(self, cfg, emit_log: Callable[[list[str]], None]):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None     # a build or stack this session started
        self.kind = ""                                 # "build" or "run"
        self.stack: dict | None = None                 # {pgid, pid, mode, started, adopted}
        self.lines: deque[str] = deque(maxlen=5000)
        self.mode = ""
        self.args: list[str] = []
        self.started_at = 0.0
        self.phase = "stopped"        # stopped|building|starting|running|stopping|exited|build_failed
        self.exit_code: int | None = None
        self.components: dict[str, dict] = {}
        self.foreign: list[dict] = []
        self.ws_listening = False
        self._pending: list[str] = []
        self._plock = threading.Lock()
        self._slock = threading.Lock()

    # ------------------------------------------------------------------ #

    @staticmethod
    def built() -> bool:
        return (ROBOT_DIR / "install" / "setup.bash").is_file() and \
            (ROBOT_DIR / "install" / "openarm_hardware").is_dir()

    def building(self) -> bool:
        return self.kind == "build" and self.proc is not None and self.proc.poll() is None

    def stack_alive(self) -> bool:
        s = self.stack
        return bool(s) and _group_alive(s["pgid"])

    def running(self) -> bool:
        """Kept for callers: is anything of ours (a build or the stack) busy?"""
        return self.building() or self.stack_alive()

    def _spawn(self, cmd: list[str], kind: str, log_path: Path) -> subprocess.Popen:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ, PYTHONUNBUFFERED="1", RCUTILS_COLORIZED_OUTPUT="0")
        self.lines.clear()
        self.exit_code = None
        self.kind = kind
        self.started_at = time.time()
        # Output goes to a file, not a pipe: the stack must not depend on this
        # console staying alive, and a later session can read it back.
        with open(log_path, "wb") as fh:
            self.proc = subprocess.Popen(cmd, cwd=str(ROBOT_DIR), env=env, stdin=subprocess.DEVNULL,
                                         stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self._follow, args=(log_path, 0, self.proc.pid, kind, self.proc),
                         daemon=True).start()
        return self.proc

    def build(self) -> None:
        if self.running():
            raise RuntimeError("The robot stack is busy. Stop it first.")
        self.phase = "building"
        self._append(["$ robot/build.sh"])
        self._spawn(["bash", str(ROBOT_DIR / "build.sh")], "build", BUILD_LOG)

    def start(self, options: dict) -> list[str]:
        if self.building():
            raise RuntimeError("A build is in progress.")
        if self.stack_alive():
            raise RuntimeError("The robot stack is already running.")
        if self.foreign:
            names = ", ".join(f"{f['label']} (pid {f['pid']}, {f['where']})" for f in self.foreign)
            raise RuntimeError(f"Another robot stack is running: {names}. Stop it first — two stacks on one "
                               "robot fight over the arms and /joint_states.")
        if not self.built():
            raise RuntimeError("The robot stack is not built yet. Click Build first.")
        args = build_args(options)
        self.mode = "real" if options.get("mode") == "real" else "sim"
        self.args = args
        self.phase = "starting"
        proc = self._spawn(["bash", str(ROBOT_DIR / "start.sh"), *args], "run", STACK_LOG)
        with self._slock:
            self.stack = {"pgid": proc.pid, "pid": proc.pid, "mode": self.mode,
                          "started": time.time(), "adopted": False}
        self._append([f"$ robot/start.sh {' '.join(args)}"])
        return args

    # ------------------------------------------------------------------ #

    def _line(self, raw: bytes) -> None:
        line = ANSI_RE.sub("", raw.decode("utf-8", "replace").rstrip())
        if "Follow mode enabled" in line and self.phase == "starting":
            self.phase = "running"
        self._append([line])

    def _follow(self, path: Path, offset: int, pgid: int, kind: str,
                proc: subprocess.Popen | None) -> None:
        """Tail a log file until the process (group) is gone, then record the end."""
        buf = b""
        try:
            fh = open(path, "rb")
            fh.seek(offset)
        except OSError:
            fh = None
        while True:
            chunk = fh.read(65536) if fh else b""
            if chunk:
                buf += chunk
                *lines, buf = buf.split(b"\n")
                for raw in lines:
                    self._line(raw)
                continue
            alive = proc.poll() is None if proc is not None else _group_alive(pgid)
            if not alive:
                if fh:
                    buf += fh.read()
                    for raw in buf.split(b"\n"):
                        if raw.strip():
                            self._line(raw)
                break
            time.sleep(0.1)
        if fh:
            fh.close()
        code = proc.wait() if proc is not None else None
        self.exit_code = code
        if kind == "build":
            self.phase = "stopped" if code == 0 and self.built() else "build_failed"
            self._append(["[build finished]" if code == 0 else f"[build failed with code {code}]"])
            return
        # Wait for the rest of the group (nodes may outlive the launcher briefly).
        for _ in range(50):
            if not _group_alive(pgid):
                break
            time.sleep(0.1)
        with self._slock:
            if self.stack and self.stack["pgid"] == pgid:
                self.stack = None
        self.phase = "stopped" if self.phase == "stopping" else "exited"
        self._append([f"[robot stack exited{'' if code is None else f' with code {code}'}]"])

    def _append(self, lines: list[str]) -> None:
        with self._plock:
            self.lines.extend(lines)
            self._pending.extend(lines)

    def drain_pending(self) -> list[str]:
        with self._plock:
            out, self._pending = self._pending, []
        return out

    def stop(self, timeout: float = 12.0) -> None:
        """Ctrl+C our stack's process group (every node shuts down), then escalate."""
        s = self.stack
        if not s or not _group_alive(s["pgid"]):
            if self.phase not in ("build_failed",):
                self.phase = "stopped"
            return
        self.phase = "stopping"
        pgid = s["pgid"]
        for sig, wait in ((signal.SIGINT, timeout), (signal.SIGTERM, 4.0), (signal.SIGKILL, 2.0)):
            try:
                os.killpg(pgid, sig)
            except ProcessLookupError:
                break
            deadline = time.time() + wait
            while time.time() < deadline and _group_alive(pgid):
                time.sleep(0.1)
            if not _group_alive(pgid):
                break
            self._append([f"[still running after {signal.Signals(sig).name}, escalating]"])
        if self.proc is not None and self.kind == "run":
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        with self._slock:
            if self.stack and self.stack["pgid"] == pgid:
                self.stack = None
        self.phase = "stopped"

    # ------------------------------------------------------------------ #

    def _adopt(self, pid: int, argv: list[str], started: float) -> None:
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return
        cmd = " ".join(argv)
        m = re.search(r"mode:=(\w+)", cmd)
        mode = "real" if m and m.group(1) == "real" else "sim"
        with self._slock:
            self.stack = {"pgid": pgid, "pid": pid, "mode": mode, "started": started, "adopted": True}
        self.mode, self.args, self.started_at = mode, [], started
        self.phase = "running"
        self.kind = "run"
        self._append([f"[found the robot stack started earlier (pid {pid}, {mode}); it can be stopped here]"])
        # Its log, if it was started with file logging and this file is its own.
        offset = None
        try:
            st = STACK_LOG.stat()
            if st.st_mtime >= started - 5:
                offset = max(0, st.st_size - 60_000)
        except OSError:
            pass
        if offset is None:
            self._append(["[its earlier output is not available]"])
        threading.Thread(target=self._follow, args=(STACK_LOG if offset is not None else Path("/nonexistent"),
                                                    offset or 0, pgid, "run", None), daemon=True).start()

    def refresh(self) -> None:
        """~1 Hz: who runs what, adopt our own leftover stack, WS port health."""
        procs = _scan()
        comps, foreign = {}, []
        for key, label, pats, _ in COMPONENTS:
            hits = [(pid, argv) for pid, argv, _ in procs
                    if any(p in _program(argv) for p in pats)
                    and not any(x in " ".join(argv) for x in (".launch.py", "ros2 launch"))]
            ours = [h for h in hits if str(ROBOT_DIR) in " ".join(h[1])]
            theirs = [h for h in hits if h not in ours]
            for pid, argv in theirs:
                foreign.append({"key": key, "label": label, "pid": pid, "where": _workspace_of(" ".join(argv))})
            comps[key] = {"label": label, "up": bool(ours), "pid": ours[0][0] if ours else None,
                          "core": True, "foreign": [{"pid": p, "where": _workspace_of(" ".join(a))} for p, a in theirs]}
        self.components, self.foreign = comps, foreign

        if not self.building() and not self.stack_alive():
            for pid, argv, started in procs:
                cmd = " ".join(argv)
                if LAUNCH_FILE in cmd and "ros2" in cmd and " launch " in f" {cmd} ":
                    self._adopt(pid, argv, started)
                    break

        port = int(self.cfg.get("launch", "ws_port") or 19191)
        self.ws_listening = port in tcp_listening_ports()
        if self.phase == "starting" and all(comps[k]["up"] for k in CORE) and self.ws_listening \
                and time.time() - self.started_at > 6:
            self.phase = "running"

    def component_log(self, key: str, lines: int = 400) -> list[str]:
        prefixes = next((c[3] for c in COMPONENTS if c[0] == key), None)
        if prefixes is None:
            raise KeyError(key)
        # Node output starts with "[name-N]"; launch status lines read "[INFO] [name-N]: ...".
        out = [ln for ln in self.lines if ln.startswith(tuple(prefixes))
               or any(f"] {p}" in ln for p in prefixes)]
        return out[-lines:]

    def snapshot(self) -> dict:
        alive = self.stack_alive()
        if self.building():
            phase = "building"
        elif alive:
            phase = self.phase if self.phase in ("starting", "running", "stopping") else "running"
        elif self.foreign:
            phase = "foreign"
        else:
            phase = self.phase if self.phase in ("exited", "build_failed") else "stopped"
        s = self.stack or {}
        return {
            "built": self.built(),
            "running": alive,
            "building": self.building(),
            "adopted": bool(alive and s.get("adopted")),
            "foreign": self.foreign,
            "external": bool(self.foreign) and not alive,
            "phase": phase,
            "mode": s.get("mode", self.mode) if alive else self.mode,
            "args": self.args,
            "uptime": round(time.time() - s.get("started", time.time())) if alive else 0,
            "exit_code": self.exit_code,
            "steps": [c[0] for c in COMPONENTS] if self.lines else [],
            "components": self.components,
            "ws_listening": self.ws_listening,
            "ws_port": int(self.cfg.get("launch", "ws_port") or 19191),
        }

"""Exoskeleton link: reads the exoskeleton over USB and forwards it through a stop gate.

What the Qnbot HMI Control AppImage does (from its bundled Electron source):
  * opens the exoskeleton's USB CDC serial port (STM32 VID 0483 / PID 5740, 2 Mbaud),
  * frames packets of 51 / 91 / 131 bytes:  0xAA | payload | XOR(payload) | 0x55,
  * wraps each frame as JSON
        {"deviceId": "qnbot-exoskeleton", "timestamp": ms, "type": "exoskeleton-realtime",
         "data": {"type": "binary", "length": n, "data": [bytes...], "parsed": {...}}}
  * sends it over a WebSocket to the forwarding address (the websocket_teleoperator node).

ExoHub does all of that itself, so the HMI app is not needed. Every frame passes
one START/STOP gate before it reaches the teleop node, so the operator always
stops the robot from one place.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import struct
import threading
import time
from collections import deque
from typing import Callable

import serial
import serial.tools.list_ports
from websockets.asyncio.client import connect as ws_connect

log = logging.getLogger("oarm_teleop.exo")

FRAME_HEADER = 0xAA
FRAME_FOOTER = 0x55
FRAME_LENGTHS = (51, 91, 131)
ENC_TO_RAD = 2 * math.pi / 16384
TRIGGER_MIN, TRIGGER_MAX = 700, 3700
JOY_MIN, JOY_MAX, JOY_CENTER, JOY_DEADZONE = 200, 3896, 2048, 200
EXO_VID, EXO_PID = 0x0483, 0x5740


# --------------------------------------------------------------------------- #
# Framing / parsing
# --------------------------------------------------------------------------- #

def xor_checksum(payload: bytes) -> int:
    c = 0
    for b in payload:
        c ^= b
    return c


def is_valid_frame(frame: bytes) -> bool:
    n = len(frame)
    return (n in FRAME_LENGTHS and frame[0] == FRAME_HEADER and frame[-1] == FRAME_FOOTER
            and xor_checksum(frame[1:-2]) == frame[-2])


class FrameSync:
    """Re-synchronising frame splitter for the raw serial byte stream.

    Same rules as the HMI's SerialAdapter, with two fixes: it waits for more bytes
    instead of discarding a header whose longer frame has not fully arrived, and it
    tries the last good frame length first, so a 91/131-byte stream cannot be
    mistaken for a 51-byte frame by a chance checksum match.
    """

    def __init__(self) -> None:
        self.buf = bytearray()
        self.last_len: int | None = None
        self.valid = 0
        self.resync_bytes = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        self.buf += chunk
        frames: list[bytes] = []
        min_len = min(FRAME_LENGTHS)
        while len(self.buf) >= min_len:
            h = self.buf.find(FRAME_HEADER)
            if h < 0:
                self.resync_bytes += len(self.buf)
                self.buf.clear()
                break
            if h > 0:
                self.resync_bytes += h
                del self.buf[:h]
                if len(self.buf) < min_len:
                    break
            order = FRAME_LENGTHS if self.last_len is None else (
                (self.last_len,) + tuple(n for n in FRAME_LENGTHS if n != self.last_len))
            matched = False
            pending = False
            for n in order:
                if len(self.buf) < n:
                    pending = True
                    continue
                cand = bytes(self.buf[:n])
                if cand[-1] == FRAME_FOOTER and xor_checksum(cand[1:-2]) == cand[-2]:
                    frames.append(cand)
                    del self.buf[:n]
                    self.last_len = n
                    self.valid += 1
                    matched = True
                    break
            if matched:
                continue
            if pending:
                break  # a longer frame may still complete
            del self.buf[:1]
            self.resync_bytes += 1
        if len(self.buf) > 4096:  # never grow without bound on garbage
            self.resync_bytes += len(self.buf)
            self.buf.clear()
        return frames


def _norm_axis(v: int) -> float:
    if abs(v - JOY_CENTER) < JOY_DEADZONE:
        return 0.0
    if v > JOY_CENTER:
        return max(-1.0, min(1.0, (v - JOY_CENTER) / (JOY_MAX - JOY_CENTER)))
    return max(-1.0, min(1.0, (v - JOY_CENTER) / (JOY_CENTER - JOY_MIN)))


def _norm_trigger(v: int) -> float:
    """0 = released (gripper open), 1 = fully pulled. (The ROS parser reports 1 - this.)"""
    if v <= TRIGGER_MIN:
        return 0.0
    if v >= TRIGGER_MAX:
        return 1.0
    return (v - TRIGGER_MIN) / (TRIGGER_MAX - TRIGGER_MIN)


def _hand(joy: tuple[int, int, int, int], joints: tuple[int, ...]) -> dict:
    x, y, btn, trig = joy
    b = btn & 0xFF
    return {
        "joints": [round(j * ENC_TO_RAD, 4) for j in joints[:7]],
        "extra": joints[7] if len(joints) > 7 else None,
        "x": round(_norm_axis(x), 3),
        "y": round(_norm_axis(y), 3),
        "trigger": round(_norm_trigger(trig), 3),
        "trigger_raw": trig,
        "buttons": {
            "stick": (b >> 0) & 1, "a": (b >> 1) & 1, "b": (b >> 2) & 1,
            "c": (b >> 3) & 1, "d": (b >> 4) & 1,
        },
        # Bit 5 is the safety switch. The teleop node forwards only while BOTH
        # switches read 0 ("pushed up").
        "switch_up": ((b >> 5) & 1) == 0,
    }


def parse_frame(frame: bytes) -> dict | None:
    """Decode a validated frame for display (mirrors ExoProtocolParser)."""
    if not is_valid_frame(frame):
        return None
    p = frame[1:-2]
    lj = struct.unpack_from("<4h", p, 0)
    rj = struct.unpack_from("<4h", p, 8)
    la = struct.unpack_from("<8h", p, 16)
    ra = struct.unpack_from("<8h", p, 32)
    out = {"length": len(frame), "format": FRAME_LENGTHS.index(len(frame)) + 1,
           "left": _hand(lj, la), "right": _hand(rj, ra), "imu": None}
    if len(p) >= 88:
        acc = struct.unpack_from("<3f", p, 48)
        gyro = struct.unpack_from("<3f", p, 60)
        quat = struct.unpack_from("<4f", p, 72)
        out["imu"] = {"acc": [round(v, 3) for v in acc], "gyro": [round(v, 3) for v in gyro],
                      "quat": [round(v, 4) for v in quat]}
    return out


LEFT_TRIGGER_AT = 1 + 6          # frame offset of the left handle's trigger (int16 LE)
VAC_ON_PULL, VAC_OFF_PULL = 0.60, 0.35   # hysteresis on the normalised pull


def left_trigger_pull(frame: bytes) -> float:
    """0 = released, 1 = fully squeezed."""
    return _norm_trigger(struct.unpack_from("<h", frame, LEFT_TRIGGER_AT)[0])


def with_left_trigger_released(frame: bytes) -> bytes:
    """Same frame, left trigger reported as released (checksum redone).
    With the vacuum tool the trigger drives the pump, so the gripper must hold still."""
    b = bytearray(frame)
    struct.pack_into("<h", b, LEFT_TRIGGER_AT, TRIGGER_MIN)
    b[-2] = xor_checksum(bytes(b[1:-2]))
    return bytes(b)


def hmi_message(frame: bytes, ts_ms: int) -> str:
    """The exact JSON envelope the Qnbot HMI forwards, so the teleop node needs no changes."""
    data = list(frame)
    return json.dumps({
        "deviceId": "qnbot-exoskeleton",
        "timestamp": ts_ms,
        "type": "exoskeleton-realtime",
        "data": {
            "type": "binary",
            "length": len(frame),
            "data": data,
            "hex": frame.hex(),
            "timestamp": ts_ms,
            "parsed": {
                "header": frame[0],
                "payload": data[1:-2],
                "checksum": frame[-2],
                "footer": frame[-1],
                "checksumValid": True,
            },
        },
    }, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Serial ports
# --------------------------------------------------------------------------- #

def _is_exo_port(p) -> bool:
    if p.vid == EXO_VID and p.pid == EXO_PID:
        return True
    text = " ".join(str(x or "") for x in (p.manufacturer, p.product, p.description, p.device)).lower()
    return "qnbot" in text and any(k in text for k in ("exo", "exoskeleton"))


def list_ports() -> list[dict]:
    out = []
    for p in serial.tools.list_ports.comports():
        if p.vid is None and not p.device.startswith(("/dev/ttyACM", "/dev/ttyUSB")):
            continue  # skip legacy on-board UARTs (/dev/ttyS*)
        out.append({
            "device": p.device,
            "description": p.description if p.description != "n/a" else "",
            "manufacturer": p.manufacturer or "",
            "vid": f"{p.vid:04x}" if p.vid is not None else "",
            "pid": f"{p.pid:04x}" if p.pid is not None else "",
            "serial": p.serial_number or "",
            "exo": _is_exo_port(p),
        })
    out.sort(key=lambda d: (not d["exo"], d["device"]))
    return out


def auto_port() -> str | None:
    for p in list_ports():
        if p["exo"]:
            return p["device"]
    return None


# --------------------------------------------------------------------------- #
# Rate meter
# --------------------------------------------------------------------------- #

class Rate:
    """Events per second over a sliding 1 s window."""

    def __init__(self) -> None:
        self._t: deque[float] = deque()
        self.total = 0

    def hit(self, now: float | None = None) -> None:
        now = now or time.monotonic()
        self._t.append(now)
        self.total += 1
        while self._t and now - self._t[0] > 1.0:
            self._t.popleft()

    @property
    def hz(self) -> float:
        now = time.monotonic()
        while self._t and now - self._t[0] > 1.0:
            self._t.popleft()
        return float(len(self._t))


# --------------------------------------------------------------------------- #
# Serial reader thread
# --------------------------------------------------------------------------- #

class SerialReader(threading.Thread):
    def __init__(self, port: str, baud: int, on_frame: Callable[[bytes, float], None],
                 on_status: Callable[[str, str], None]):
        super().__init__(daemon=True, name=f"exo-serial-{port}")
        self.port = port
        self.baud = baud
        self.on_frame = on_frame
        self.on_status = on_status
        self._halt = threading.Event()
        self._ser: serial.Serial | None = None
        self.sync = FrameSync()

    def stop(self) -> None:
        self._halt.set()
        ser = self._ser
        if ser is not None:
            try:
                ser.cancel_read()
            except Exception:
                pass

    def run(self) -> None:
        backoff = 1.5
        while not self._halt.is_set():
            try:
                self.on_status("connecting", "")
                self._ser = serial.Serial(self.port, self.baud, timeout=0.05, exclusive=True)
                self.on_status("connected", "")
                backoff = 1.5
                self.sync = FrameSync()
                while not self._halt.is_set():
                    chunk = self._ser.read(self._ser.in_waiting or 1)
                    if not chunk:
                        continue
                    now = time.time()
                    for f in self.sync.feed(chunk):
                        self.on_frame(f, now)
            except (serial.SerialException, OSError) as e:
                msg = str(e)
                if "busy" in msg.lower() or "lock" in msg.lower() or "Errno 16" in msg:
                    msg = f"{self.port} is busy — another program (for example the Qnbot HMI app, or a second OArm Teleop) has it open."
                self.on_status("error", msg)
            finally:
                if self._ser is not None:
                    try:
                        self._ser.close()
                    except Exception:
                        pass
                    self._ser = None
            if not self._halt.wait(backoff):
                backoff = min(backoff * 1.5, 6.0)
                continue  # retry after unplug / busy
        self.on_status("disconnected", "")


# --------------------------------------------------------------------------- #
# Hub
# --------------------------------------------------------------------------- #

class ExoHub:
    """Reads exoskeleton frames over USB and gates them to the teleop node."""

    def __init__(self, cfg, notify: Callable[[str, str], None]):
        self.cfg = cfg
        self.notify = notify               # (level, message) -> toast in the UI
        self.loop: asyncio.AbstractEventLoop | None = None

        # USB
        self.reader: SerialReader | None = None
        self.usb_status = "disconnected"
        self.usb_error = ""
        self.usb_port = ""
        self._last_toast = ""
        self.rx = Rate()
        self.last_rx = 0.0
        self.latest: bytes | None = None
        self.latest_ts = 0.0


        # Forwarding gate
        self.forwarding = False
        self.target = ""
        self.out_connected = False
        self.tx = Rate()
        self.dropped = 0
        self.last_error = ""
        self._ws = None
        self._queue: asyncio.Queue[str] | None = None
        self._sender: asyncio.Task | None = None
        self._gate_lock = asyncio.Lock()
        self.forward_started_at = 0.0

        # Left tool. "vacuum": the left trigger switches the pump (edges only,
        # while forwarding) and the gripper is held open.
        self.left_tool = cfg.get("robot", "left_tool", default="gripper")
        self.vacuum = None                   # VacuumLink, set by the server
        self._trigger_pulled: bool | None = None

        # "usb": the exoskeleton is on this PC. "remote": frames arrive by UDP from
        # the operator PC (robot role); the gate, watchdog and vacuum logic are the same.
        self.source = "usb"
        self.remote_link = None              # remote.RobotLink in the robot role
        self.frame_sink = None               # operator role: remote.OperatorLink.push
        self.stalled = False
        self._wd_error = False
        self._wd_error_at = 0.0

    def attach(self, loop: asyncio.AbstractEventLoop) -> None:
        self.loop = loop
        self._queue = asyncio.Queue(maxsize=4)

    # ---------------- USB ----------------

    def connect_usb(self, port: str | None = None) -> str:
        self.disconnect_usb()
        port = (port or self.cfg.get("exo", "port") or "auto").strip()
        if port == "auto":
            found = auto_port()
            if not found:
                raise RuntimeError("No Qnbot exoskeleton found (USB 0483:5740). Plug it in or pick a port.")
            port = found
        self.cfg.update({"exo": {"port": self.cfg.get("exo", "port") or "auto"}})
        self.usb_port = port
        self.usb_error = ""
        baud = int(self.cfg.get("exo", "baud") or 2000000)
        self.reader = SerialReader(port, baud, self._frame_from_thread, self._usb_status_from_thread)
        self.reader.start()
        return port

    def disconnect_usb(self) -> None:
        r, self.reader = self.reader, None
        if r is not None:
            r.stop()
            r.join(timeout=2)
        self.usb_status = "disconnected"

    def _usb_status_from_thread(self, status: str, err: str) -> None:
        def apply():
            self.usb_status = status
            if err:
                self.usb_error = err
            elif status == "connected":
                self.usb_error = ""
            # Toast once per problem, not on every retry; a new error or a
            # successful connect re-arms it.
            if status == "connected":
                self._last_toast = ""
            elif status == "error" and err != self._last_toast:
                self._last_toast = err
                self.notify("warn", err or "Exoskeleton serial error")
        if self.loop:
            self.loop.call_soon_threadsafe(apply)

    def _frame_from_thread(self, frame: bytes, ts: float) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(self.on_frame, frame, ts)

    def on_frame(self, frame: bytes, ts: float) -> None:
        """Called on the event loop for every frame read from USB."""
        self.rx.hit()
        self.last_rx = time.monotonic()
        if self.frame_sink is not None:      # operator role: straight to the robot PC
            self.frame_sink(frame)
        self.latest = frame
        self.latest_ts = ts
        if not self.forwarding or self._queue is None:
            return
        if self.left_tool == "vacuum":
            self._vacuum_from_trigger(frame)
            frame = with_left_trigger_released(frame)
        msg = hmi_message(frame, int(ts * 1000))
        # Freshest-frame policy: if the link stalls, drop the oldest instead of
        # building up latency.
        if self._queue.full():
            try:
                self._queue.get_nowait()
                self.dropped += 1
            except asyncio.QueueEmpty:
                pass
        self._queue.put_nowait(msg)

    def _vacuum_from_trigger(self, frame: bytes) -> None:
        """Squeeze -> on, release -> off. Edges only: starting teleop while a box
        is held and the trigger is relaxed must not drop the box."""
        pull = left_trigger_pull(frame)
        prev = self._trigger_pulled
        if prev is None:                       # first frame after Start: just learn the state
            self._trigger_pulled = pull >= VAC_ON_PULL
            return
        if not prev and pull >= VAC_ON_PULL:
            self._trigger_pulled = True
            if self.vacuum:
                self.vacuum.set(True, "left trigger squeezed")
        elif prev and pull <= VAC_OFF_PULL:
            self._trigger_pulled = False
            if self.vacuum:
                self.vacuum.set(False, "left trigger released")

    def set_left_tool(self, tool: str) -> None:
        if tool not in ("gripper", "vacuum"):
            raise ValueError("left tool must be 'gripper' or 'vacuum'")
        self.left_tool = tool
        self._trigger_pulled = None
        self.cfg.update({"robot": {"left_tool": tool}})

    # ---------------- watchdog ----------------

    HOLD_S = 0.3     # no fresh frame for this long: the arms are holding ("stalled")
    STOP_S = 1.0     # ... for this long: forwarding stops; Start is needed again

    def watchdog(self) -> str | None:
        """Called ~30 Hz. Returns a reason when forwarding must stop."""
        now = time.monotonic()
        if not self.forwarding:
            self.stalled = False
            # Once data has been flowing again for 2 s, the "link lost" note has done its job.
            if self._wd_error and self.last_rx and now - self.last_rx < 0.3 and self.rx.hz > 20 \
                    and now - self._wd_error_at > 2.0:
                self._wd_error = False
                self.last_error = ""
            return None
        age = now - max(self.last_rx, self.forward_started_at)
        self.stalled = age > self.HOLD_S
        if age > self.STOP_S:
            self._wd_error, self._wd_error_at = True, now
            if self.source == "remote":
                return "No exoskeleton data from the operator PC for 1 s — forwarding stopped, the arms hold. " \
                       "Press Start when the link is back."
            return "Exoskeleton data stopped for 1 s — forwarding stopped, the arms hold."
        return None

    # ---------------- gate ----------------

    async def start_forwarding(self) -> None:
        async with self._gate_lock:
            if self.forwarding:
                return
            if not self.last_rx or time.monotonic() - self.last_rx > 0.5:
                raise RuntimeError("No exoskeleton data — " + (
                    "is the operator PC connected and sending?" if self.source == "remote"
                    else "connect the exoskeleton first."))
            if self.source == "remote" and self.remote_link is not None:
                from .remote import link_problem
                problem = link_problem(self.remote_link.snapshot())
                if problem:
                    raise RuntimeError(f"Remote link not good enough for teleop: {problem}")
            self.target = self.cfg.teleop_target()
            try:
                ws = await asyncio.wait_for(
                    ws_connect(self.target, compression=None, open_timeout=2, max_queue=4,
                               ping_interval=10, ping_timeout=10),
                    timeout=3,
                )
            except Exception as e:
                log.info("teleop connect to %s failed: %r", self.target, e)
                self.last_error = f"Teleop node not reachable at {self.target}."
                raise RuntimeError(self.last_error + " Start the pipeline first.") from e
            self._ws = ws
            self.out_connected = True
            while self._queue and not self._queue.empty():
                self._queue.get_nowait()
            self._trigger_pulled = None
            self.forwarding = True
            self.forward_started_at = time.monotonic()
            self.last_error = ""
            self._sender = asyncio.create_task(self._send_loop(ws))

    async def stop_forwarding(self, reason: str = "") -> None:
        async with self._gate_lock:
            was = self.forwarding
            self.forwarding = False
            while self._queue and not self._queue.empty():
                self._queue.get_nowait()
            ws, self._ws = self._ws, None
            task, self._sender = self._sender, None
            if task and task is not asyncio.current_task():
                task.cancel()
            if ws is not None:
                try:
                    await asyncio.wait_for(ws.close(), timeout=1)
                except Exception:
                    pass
            self.out_connected = False
            if was and reason:
                self.last_error = reason
                self.notify("error", reason)

    async def _send_loop(self, ws) -> None:
        assert self._queue is not None
        try:
            while self.forwarding:
                msg = await self._queue.get()
                await ws.send(msg)
                self.tx.hit()
        except asyncio.CancelledError:
            return
        except Exception as e:
            # Fail safe: never silently reconnect into a moving robot.
            log.warning("teleop link lost: %s", e)
            asyncio.create_task(self.stop_forwarding("Teleop link lost — forwarding stopped. The arms hold their last pose."))

    # ---------------- state ----------------

    def clear_error(self) -> None:
        if not self.forwarding:
            self.last_error = ""

    def snapshot(self) -> dict:
        now = time.monotonic()
        stale = (now - self.last_rx) > 0.5 if self.last_rx else True
        parsed = parse_frame(self.latest) if (self.latest and not stale) else None
        gate_open = bool(parsed and parsed["left"]["switch_up"] and parsed["right"]["switch_up"])
        return {
            "usb": {"status": self.usb_status, "port": self.usb_port, "error": self.usb_error,
                    "hz": self.rx.hz,
                    "resync": self.reader.sync.resync_bytes if self.reader else 0},
            "rx_hz": self.rx.hz,
            "source": self.source,
            "stalled": self.stalled,
            "streaming": not stale,
            "forwarding": self.forwarding,
            "forward_for": round(now - self.forward_started_at, 1) if self.forwarding else 0,
            "target": self.target or self.cfg.teleop_target(),
            "out_connected": self.out_connected,
            "tx_hz": self.tx.hz,
            "dropped": self.dropped,
            "error": self.last_error,
            "switch_gate_open": gate_open,
            "frame": parsed,
            "left_tool": self.left_tool,
        }

    async def shutdown(self) -> None:
        await self.stop_forwarding()
        self.disconnect_usb()

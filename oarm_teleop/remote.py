"""Remote operation: exoskeleton frames from the operator PC to the robot PC over UDP.

Runs inside a VPN tunnel (Tailscale / WireGuard). UDP instead of WebSocket/TCP: on
the internet a single lost TCP segment stalls every later frame for a round trip,
then releases them in a burst — the arm stutters and lunges. Here every packet
stands alone and only the newest one is used, so a lost packet just means the
next frame (10 ms later) wins.

Packets (little endian), each followed by a 16-byte HMAC-SHA256 tag keyed with the
shared pairing token, so nothing else on the network can inject motion:

  frame  'OAX1' seq:u32 t_send_us:u64 rtt_ms:u16 jitter_ms:u16 len:u8 frame[len]
  ping   'OAP1' seq:u32 t1_us:u64
  pong   'OAQ1' seq:u32 t1_us:u64 t2_us:u64 t3_us:u64      (robot -> operator)

Freshness without synchronised clocks: the robot tracks the smallest
(arrival - t_send) seen over the last 30 s — the fastest path plus the clock
offset — and drops frames that arrive more than STALE_MS later than that.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import socket
import statistics
import struct
import subprocess
import time
from collections import deque
from typing import Callable

from .exo import Rate

log = logging.getLogger("oarm_teleop.remote")

UDP_PORT = 8101
SEND_HZ = 100            # the teleop node uses 100 Hz; more only costs bandwidth
PING_HZ = 10
STALE_MS = 120           # drop frames this much later than the fastest path
MAC_LEN = 16

FRAME = struct.Struct("<4sIQHHB")
PING = struct.Struct("<4sIQ")
PONG = struct.Struct("<4sIQQQ")
M_FRAME, M_PING, M_PONG = b"OAX1", b"OAP1", b"OAQ1"

# Link limits for Start (remote): above these, teleop is refused.
MAX_RTT_MS = 150
MAX_JITTER_MS = 40
MAX_LOSS_PCT = 2.0


def now_us() -> int:
    return time.time_ns() // 1000


def _mac(key: bytes, body: bytes) -> bytes:
    return hmac.new(key, body, hashlib.sha256).digest()[:MAC_LEN]


def seal(key: bytes, body: bytes) -> bytes:
    return body + _mac(key, body)


def open_sealed(key: bytes, packet: bytes) -> bytes | None:
    if len(packet) <= MAC_LEN:
        return None
    body, tag = packet[:-MAC_LEN], packet[-MAC_LEN:]
    return body if hmac.compare_digest(tag, _mac(key, body)) else None


def key_from_token(token: str) -> bytes:
    return hashlib.sha256(("oarm-teleop:" + token).encode()).digest()


def pack_frame(key: bytes, seq: int, t_us: int, rtt_ms: float, jitter_ms: float, frame: bytes) -> bytes:
    body = FRAME.pack(M_FRAME, seq & 0xFFFFFFFF, t_us, min(65535, int(rtt_ms)), min(65535, int(jitter_ms)),
                      len(frame)) + frame
    return seal(key, body)


def unpack(key: bytes, packet: bytes) -> dict | None:
    body = open_sealed(key, packet)
    if body is None or len(body) < 4:
        return None
    magic = body[:4]
    try:
        if magic == M_FRAME:
            _, seq, t_us, rtt, jit, n = FRAME.unpack_from(body)
            frame = body[FRAME.size:FRAME.size + n]
            if len(frame) != n:
                return None
            return {"kind": "frame", "seq": seq, "t_us": t_us, "rtt_ms": rtt, "jitter_ms": jit, "frame": frame}
        if magic == M_PING:
            _, seq, t1 = PING.unpack_from(body)
            return {"kind": "ping", "seq": seq, "t1": t1}
        if magic == M_PONG:
            _, seq, t1, t2, t3 = PONG.unpack_from(body)
            return {"kind": "pong", "seq": seq, "t1": t1, "t2": t2, "t3": t3}
    except struct.error:
        return None
    return None


def tunnel_ip() -> str | None:
    """This PC's Tailscale / WireGuard address, if it has one."""
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=2).stdout.split()
        if out:
            return out[0]
    except Exception:
        pass
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=2).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) > 3 and parts[1].startswith(("tailscale", "wg")):
                return parts[3].split("/")[0]
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- #
# Robot side
# --------------------------------------------------------------------------- #

class StaleFilter:
    """Tracks the fastest observed (arrival - send) and measures each frame's lateness."""

    def __init__(self, window_s: float = 30.0):
        self.window_s = window_s
        self._mins: deque[tuple[float, int]] = deque()   # (bucket start, min delta) per second

    def lateness_ms(self, t_send_us: int, t_arrive_us: int) -> float:
        delta = t_arrive_us - t_send_us
        now = time.monotonic()
        bucket = int(now)
        if self._mins and self._mins[-1][0] == bucket:
            if delta < self._mins[-1][1]:
                self._mins[-1] = (bucket, delta)
        else:
            self._mins.append((bucket, delta))
        while self._mins and now - self._mins[0][0] > self.window_s:
            self._mins.popleft()
        base = min(d for _, d in self._mins)
        return (delta - base) / 1000.0


class RobotLink(asyncio.DatagramProtocol):
    """Receives operator frames, answers pings, keeps link statistics."""

    def __init__(self, key: bytes, on_frame: Callable[[bytes, float], None]):
        self.key = key
        self.on_frame = on_frame
        self.transport: asyncio.DatagramTransport | None = None
        self.peer: tuple[str, int] | None = None
        self.last_seq: int | None = None
        self.stale = StaleFilter()
        self.rx = Rate()
        self.received = deque(maxlen=600)      # (mono time, seq) for loss over the last seconds
        self.last_rx_mono = 0.0
        self.last_fresh_mono = 0.0
        self.lateness = deque(maxlen=200)
        self.stale_dropped = 0
        self.out_of_order = 0
        self.rejected = 0
        self.op_rtt_ms = 0
        self.op_jitter_ms = 0

    def connection_made(self, transport) -> None:
        self.transport = transport

    def datagram_received(self, data: bytes, addr) -> None:
        msg = unpack(self.key, data)
        if msg is None:
            self.rejected += 1          # wrong token or garbage
            return
        t_arrive = now_us()
        if msg["kind"] == "ping":
            reply = PONG.pack(M_PONG, msg["seq"], msg["t1"], t_arrive, now_us())
            if self.transport:
                self.transport.sendto(seal(self.key, reply), addr)
            self.peer = addr
            return
        if msg["kind"] != "frame":
            return
        self.peer = addr
        mono = time.monotonic()
        self.last_rx_mono = mono
        self.received.append((mono, msg["seq"]))
        self.op_rtt_ms, self.op_jitter_ms = msg["rtt_ms"], msg["jitter_ms"]
        # Newest only: anything older than what we already used is discarded.
        if self.last_seq is not None and ((msg["seq"] - self.last_seq) & 0xFFFFFFFF) > 0x7FFFFFFF:
            self.out_of_order += 1
            return
        if self.last_seq is not None and msg["seq"] == self.last_seq:
            return
        self.last_seq = msg["seq"]
        late = self.stale.lateness_ms(msg["t_us"], t_arrive)
        self.lateness.append(late)
        if late > STALE_MS:
            self.stale_dropped += 1
            return
        self.last_fresh_mono = mono
        self.rx.hit(mono)
        self.on_frame(msg["frame"], t_arrive / 1e6)

    def loss_pct(self, window_s: float = 5.0) -> float:
        now = time.monotonic()
        seqs = [s for t, s in self.received if now - t <= window_s]
        if len(seqs) < 10:
            return 0.0
        span = ((max(seqs) - min(seqs)) & 0xFFFFFFFF) + 1
        return max(0.0, 100.0 * (1 - len(set(seqs)) / span))

    def snapshot(self) -> dict:
        now = time.monotonic()
        lat = sorted(self.lateness)
        return {
            "peer": f"{self.peer[0]}" if self.peer else "",
            "connected": bool(self.last_rx_mono) and now - self.last_rx_mono < 1.5,
            "rx_hz": self.rx.hz,
            "frame_age_ms": round((now - self.last_fresh_mono) * 1000) if self.last_fresh_mono else None,
            "lateness_p95_ms": round(lat[int(len(lat) * 0.95) - 1], 1) if len(lat) >= 20 else None,
            "loss_pct": round(self.loss_pct(), 1),
            "stale_dropped": self.stale_dropped,
            "rejected": self.rejected,
            "rtt_ms": self.op_rtt_ms,
            "jitter_ms": self.op_jitter_ms,
        }


def link_problem(s: dict) -> str | None:
    """Why the remote link is not good enough to start teleop (None = fine)."""
    if not s.get("connected"):
        return "No exoskeleton data from the operator PC."
    if s.get("rtt_ms", 0) > MAX_RTT_MS:
        return f"Round trip {s['rtt_ms']} ms is above {MAX_RTT_MS} ms."
    if s.get("jitter_ms", 0) > MAX_JITTER_MS:
        return f"Jitter {s['jitter_ms']} ms is above {MAX_JITTER_MS} ms."
    if s.get("loss_pct", 0) > MAX_LOSS_PCT:
        return f"Packet loss {s['loss_pct']}% is above {MAX_LOSS_PCT}%."
    return None


async def start_robot_link(host: str, port: int, key: bytes, on_frame) -> tuple[asyncio.DatagramTransport, RobotLink]:
    loop = asyncio.get_running_loop()
    return await loop.create_datagram_endpoint(lambda: RobotLink(key, on_frame), local_addr=(host, port))


# --------------------------------------------------------------------------- #
# Operator side
# --------------------------------------------------------------------------- #

class OperatorLink(asyncio.DatagramProtocol):
    """Sends the newest exo frame at SEND_HZ and pings the robot for RTT."""

    def __init__(self, key: bytes):
        self.key = key
        self.transport: asyncio.DatagramTransport | None = None
        self.seq = 0
        self.ping_seq = 0
        self.latest: bytes | None = None
        self.latest_new = False
        self.tx = Rate()
        self.rtts: deque[float] = deque(maxlen=50)
        self.pings_sent: deque[tuple[int, float]] = deque(maxlen=100)
        self.pongs: set[int] = set()
        self.last_pong_mono = 0.0
        self.offset_ms = 0.0
        self.send_errors = 0

    def connection_made(self, transport) -> None:
        self.transport = transport

    def error_received(self, exc) -> None:      # e.g. ICMP unreachable while the robot is down
        self.send_errors += 1

    def datagram_received(self, data: bytes, addr) -> None:
        msg = unpack(self.key, data)
        if not msg or msg["kind"] != "pong":
            return
        t4 = now_us()
        rtt = ((t4 - msg["t1"]) - (msg["t3"] - msg["t2"])) / 1000.0
        if rtt >= 0:
            self.rtts.append(rtt)
            self.offset_ms = ((msg["t2"] - msg["t1"]) + (msg["t3"] - t4)) / 2000.0
        self.pongs.add(msg["seq"])
        self.last_pong_mono = time.monotonic()

    def push(self, frame: bytes) -> None:
        self.latest, self.latest_new = frame, True

    @property
    def rtt_ms(self) -> float:
        return statistics.median(self.rtts) if self.rtts else 0.0

    @property
    def jitter_ms(self) -> float:
        if len(self.rtts) < 3:
            return 0.0
        r = list(self.rtts)
        return statistics.mean(abs(a - b) for a, b in zip(r, r[1:]))

    def ping_loss_pct(self) -> float:
        now = time.monotonic()
        sent = [(s, t) for s, t in self.pings_sent if 1.0 < now - t < 6.0]
        if not sent:
            return 0.0
        return 100.0 * sum(1 for s, _ in sent if s not in self.pongs) / len(sent)

    async def run(self) -> None:
        period = 1.0 / SEND_HZ
        next_ping = 0.0
        while True:
            t0 = time.monotonic()
            if self.transport is not None:
                if self.latest_new and self.latest is not None:
                    # Only send when the exoskeleton produced something new: if it
                    # stops, the robot's watchdog must notice, not see repeats.
                    self.latest_new = False
                    self.seq += 1
                    try:
                        self.transport.sendto(pack_frame(self.key, self.seq, now_us(), self.rtt_ms, self.jitter_ms,
                                                         self.latest))
                        self.tx.hit()
                    except OSError:
                        self.send_errors += 1
                if t0 >= next_ping:
                    next_ping = t0 + 1.0 / PING_HZ
                    self.ping_seq += 1
                    self.pings_sent.append((self.ping_seq, t0))
                    try:
                        self.transport.sendto(seal(self.key, PING.pack(M_PING, self.ping_seq, now_us())))
                    except OSError:
                        self.send_errors += 1
            await asyncio.sleep(max(0.0, period - (time.monotonic() - t0)))

    def snapshot(self) -> dict:
        now = time.monotonic()
        return {
            "robot_reachable": bool(self.last_pong_mono) and now - self.last_pong_mono < 1.5,
            "rtt_ms": round(self.rtt_ms, 1),
            "jitter_ms": round(self.jitter_ms, 1),
            "ping_loss_pct": round(self.ping_loss_pct(), 1),
            "tx_hz": self.tx.hz,
        }


async def start_operator_link(robot_host: str, port: int, key: bytes) -> tuple[asyncio.DatagramTransport, OperatorLink]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(robot_host, port, family=socket.AF_INET, type=socket.SOCK_DGRAM)
    addr = infos[0][4]
    return await loop.create_datagram_endpoint(lambda: OperatorLink(key), remote_addr=addr)

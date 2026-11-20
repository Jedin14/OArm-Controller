"""Unit tests for exoskeleton framing, parsing and the HMI-compatible envelope."""

import json
import random
import struct

from oarm_teleop.exo import FRAME_FOOTER, FRAME_HEADER, FrameSync, hmi_message, parse_frame, xor_checksum


def make_frame(left_joints=(0,) * 8, right_joints=(0,) * 8, left_btn=0, right_btn=0,
               left_trig=700, right_trig=700, imu=False):
    payload = struct.pack("<4h", 2048, 2048, left_btn, left_trig)
    payload += struct.pack("<4h", 2048, 2048, right_btn, right_trig)
    payload += struct.pack("<8h", *left_joints) + struct.pack("<8h", *right_joints)
    if imu:
        payload += struct.pack("<10f", 0.1, 0.2, 9.8, 0, 0, 0, 1, 0, 0, 0)
    return bytes([FRAME_HEADER]) + payload + bytes([xor_checksum(payload), FRAME_FOOTER])


def test_lengths():
    assert len(make_frame()) == 51
    assert len(make_frame(imu=True)) == 91


def test_sync_split_and_garbage():
    frames = [make_frame(left_joints=(i,) * 8) for i in range(20)]
    stream = b"\x01\x02\xaa\x55" + b"".join(frames)
    sync = FrameSync()
    out = []
    rnd = random.Random(1)
    i = 0
    while i < len(stream):
        n = rnd.randint(1, 40)
        out += sync.feed(stream[i:i + n])
        i += n
    assert out == frames


def test_sync_waits_for_long_frames():
    """A 91-byte frame split mid-way must not be discarded."""
    f = make_frame(imu=True)
    sync = FrameSync()
    assert sync.feed(f[:60]) == []
    assert sync.feed(f[60:]) == [f]


def test_parse_values():
    f = make_frame(left_joints=(4096, 0, 0, 0, 0, 0, 0, 0), left_btn=0, right_btn=1 << 5, left_trig=3700)
    p = parse_frame(f)
    assert abs(p["left"]["joints"][0] - 1.5708) < 1e-3       # 4096 ticks = pi/2
    assert p["left"]["switch_up"] is True
    assert p["right"]["switch_up"] is False                   # bit 5 set = switch down
    assert p["left"]["trigger"] == 1.0


def test_envelope_matches_hmi():
    f = make_frame()
    msg = json.loads(hmi_message(f, 123))
    assert msg["type"] == "exoskeleton-realtime"
    assert msg["deviceId"] == "qnbot-exoskeleton"
    assert msg["data"]["type"] == "binary"
    assert bytes(msg["data"]["data"]) == f
    assert msg["data"]["parsed"]["checksumValid"] is True


def test_left_trigger_rewrite_keeps_frame_valid():
    from oarm_teleop.exo import is_valid_frame, left_trigger_pull, with_left_trigger_released
    f = make_frame(left_trig=3700, right_trig=3000)
    assert left_trigger_pull(f) == 1.0
    g = with_left_trigger_released(f)
    assert is_valid_frame(g)
    assert left_trigger_pull(g) == 0.0
    assert parse_frame(g)["right"]["trigger_raw"] == 3000      # right gripper untouched


def test_vacuum_follows_trigger_edges_only():
    from oarm_teleop.exo import ExoHub

    class Cfg:
        def get(self, *k, default=None):
            return "vacuum" if k == ("robot", "left_tool") else default

    class Vac:
        def __init__(self):
            self.calls = []

        def set(self, on, why=""):
            self.calls.append(on)

    hub = ExoHub(Cfg(), lambda *a: None)
    hub.vacuum = Vac()
    pulled, released = make_frame(left_trig=3700), make_frame(left_trig=700)
    hub._vacuum_from_trigger(released)      # first frame only learns the state
    hub._vacuum_from_trigger(released)
    assert hub.vacuum.calls == []           # no edge, no change (a held box stays held)
    hub._vacuum_from_trigger(pulled)
    hub._vacuum_from_trigger(pulled)
    hub._vacuum_from_trigger(released)
    assert hub.vacuum.calls == [True, False]

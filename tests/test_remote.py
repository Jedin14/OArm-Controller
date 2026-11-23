"""Remote link: authentication, newest-only delivery, staleness, ping/pong, link limits, watchdog."""

import asyncio
import time

from oarm_teleop import remote as rm
from oarm_teleop.exo import ExoHub

KEY = rm.key_from_token("pair-123")


def test_roundtrip_and_wrong_token_rejected():
    pkt = rm.pack_frame(KEY, 7, 1234, 42.6, 3.2, b"\xaa" + b"\x01" * 49 + b"\x55")
    m = rm.unpack(KEY, pkt)
    assert m["kind"] == "frame" and m["seq"] == 7 and m["rtt_ms"] == 42 and len(m["frame"]) == 51
    assert rm.unpack(rm.key_from_token("other"), pkt) is None          # wrong pairing code
    tampered = bytearray(pkt)
    tampered[20] ^= 1
    assert rm.unpack(KEY, bytes(tampered)) is None                       # modified in transit


def test_stale_filter_measures_lateness_against_fastest_path():
    f = rm.StaleFilter()
    assert f.lateness_ms(1_000_000, 1_050_000) == 0.0                    # first = baseline (incl. clock offset)
    assert abs(f.lateness_ms(2_000_000, 2_050_000)) < 1e-6
    assert abs(f.lateness_ms(3_000_000, 3_250_000) - 200.0) < 1e-6       # 200 ms behind the fastest path


class Sink:
    def __init__(self):
        self.frames = []

    def __call__(self, frame, ts):
        self.frames.append(frame)


class FakeTransport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr=None):
        self.sent.append((data, addr))


def test_robot_link_newest_only_and_stale_drop():
    sink = Sink()
    link = rm.RobotLink(KEY, sink)
    link.connection_made(FakeTransport())
    now = rm.now_us()
    link.datagram_received(rm.pack_frame(KEY, 10, now, 20, 2, b"A"), ("10.0.0.2", 5000))
    link.datagram_received(rm.pack_frame(KEY, 9, now, 20, 2, b"old"), ("10.0.0.2", 5000))      # out of order
    link.datagram_received(rm.pack_frame(KEY, 11, now - 400_000, 20, 2, b"late"), ("10.0.0.2", 5000))
    link.datagram_received(b"garbage" * 5, ("10.0.0.9", 1))
    assert sink.frames == [b"A"]
    assert link.out_of_order == 1 and link.stale_dropped == 1 and link.rejected == 1


def test_ping_pong_gives_rtt():
    robot = rm.RobotLink(KEY, Sink())
    rt = FakeTransport()
    robot.connection_made(rt)
    op = rm.OperatorLink(KEY)
    ping = rm.seal(KEY, rm.PING.pack(rm.M_PING, 1, rm.now_us() - 30_000))   # sent "30 ms ago"
    robot.datagram_received(ping, ("10.0.0.2", 5000))
    op.datagram_received(rt.sent[0][0], ("10.0.0.1", 8101))
    assert 25 <= op.rtt_ms <= 60
    assert op.snapshot()["robot_reachable"]


def test_link_limits():
    good = {"connected": True, "rtt_ms": 40, "jitter_ms": 5, "loss_pct": 0.2}
    assert rm.link_problem(good) is None
    assert "Round trip" in rm.link_problem({**good, "rtt_ms": 200})
    assert "loss" in rm.link_problem({**good, "loss_pct": 5})
    assert "No exoskeleton" in rm.link_problem({**good, "connected": False})


class Cfg:
    def get(self, *k, default=None):
        return default

    def teleop_target(self):
        return "ws://127.0.0.1:1"


def test_watchdog_holds_then_stops():
    hub = ExoHub(Cfg(), lambda *a: None)
    hub.source = "remote"
    hub.forwarding = True
    hub.forward_started_at = time.monotonic() - 5
    hub.last_rx = time.monotonic()
    assert hub.watchdog() is None and not hub.stalled
    hub.last_rx = time.monotonic() - 0.5
    assert hub.watchdog() is None and hub.stalled            # holding
    hub.last_rx = time.monotonic() - 1.2
    assert "operator PC" in hub.watchdog()                  # must stop


def test_start_refused_without_fresh_data_or_on_bad_link():
    hub = ExoHub(Cfg(), lambda *a: None)
    hub.attach(asyncio.new_event_loop())

    async def go():
        try:
            await hub.start_forwarding()
        except RuntimeError as e:
            return str(e)

    assert "No exoskeleton data" in asyncio.run(go())
    hub.source = "remote"
    hub.last_rx = time.monotonic()

    class BadLink:
        def snapshot(self):
            return {"connected": True, "rtt_ms": 400, "jitter_ms": 5, "loss_pct": 0}

    hub.remote_link = BadLink()
    assert "Round trip" in asyncio.run(go())


def test_link_lost_note_clears_once_data_flows_again():
    hub = ExoHub(Cfg(), lambda *a: None)
    hub.forwarding = True
    hub.forward_started_at = time.monotonic() - 5
    hub.last_rx = time.monotonic() - 2
    reason = hub.watchdog()
    assert reason
    hub.forwarding, hub.last_error = False, reason          # what stop_forwarding() does
    hub._wd_error_at -= 3                                    # pretend the stop was 3 s ago
    for _ in range(30):
        hub.rx.hit()
    hub.last_rx = time.monotonic()
    hub.watchdog()
    assert hub.last_error == ""

"""H.264 for remote viewers: encoder, keyframes for newcomers, codec string, backlog handling."""

import asyncio

import numpy as np
import pytest

from oarm_teleop import video

pytestmark = pytest.mark.skipif(not video.available(), reason="PyAV not installed")


def frame(i: int, w: int = 320, h: int = 240):
    img = np.zeros((h, w, 3), np.uint8)
    img[:, :, 0] = np.arange(w, dtype=np.uint8)[None, :]
    img[(i * 7) % h:(i * 7) % h + 20, :, 1] = 255        # a moving bar
    return img


def drain(v: video.Viewer):
    out = []
    while not v.queue.empty():
        out.append(v.queue.get_nowait())
    return out


def run_encoder(stream: video.H264Stream, n: int, start: int = 0) -> None:
    for i in range(start, start + n):
        stream.encode(frame(i))


def test_bitrate_scales_with_resolution_and_is_clamped():
    assert 700_000 < video.bitrate_for(640, 480, 30) < 800_000
    assert 2_000_000 < video.bitrate_for(1280, 720, 30) < 2_300_000
    assert video.bitrate_for(160, 120, 5) == 400_000
    assert video.bitrate_for(3840, 2160, 60) == 4_000_000


def test_codec_string_from_sps():
    sps = b"\x00\x00\x00\x01\x67\x42\xc0\x1f\xab\xcd"
    assert video.codec_string(b"\x00\x00\x00\x01\x09\xf0" + sps) == "avc1.42c01f"
    assert video.codec_string(b"\x00\x00\x00\x01\x41\x9a") is None      # no SPS in a delta frame


def test_idle_until_someone_watches():
    s = video.H264Stream("cam")
    assert not s.active
    run_encoder(s, 3)
    assert s.ctx is None                                              # nothing encoded for nobody


def test_viewer_starts_on_a_keyframe_with_sps_and_frees_encoder():
    async def main():
        s = video.H264Stream("cam")
        v = s.add(asyncio.get_running_loop())
        run_encoder(s, 5)                                             # fewer than the queue holds
        await asyncio.sleep(0.05)                                     # let call_soon_threadsafe deliver
        got = drain(v)
        assert got, "no access units"
        key, data = got[0]
        assert key, "first access unit must be a keyframe"
        assert video.codec_string(data).startswith("avc1.42")         # baseline profile
        assert any(not k for k, _ in got[1:]), "expected delta frames after the keyframe"
        assert len(got) == 5                                          # zero frame lag: one AU per frame
        s.remove(v)
        assert not s.active and s.ctx is None
    asyncio.run(main())


def test_new_viewer_gets_a_keyframe_immediately():
    async def main():
        s = video.H264Stream("cam")
        loop = asyncio.get_running_loop()
        a = s.add(loop)
        run_encoder(s, 5)
        await asyncio.sleep(0.05)
        drain(a)
        b = s.add(loop)                                               # joins mid-GOP
        run_encoder(s, 2, start=5)
        await asyncio.sleep(0.05)
        got = drain(b)
        assert got and got[0][0], "newcomer must start at a keyframe without waiting for the GOP"
        s.remove(a)
        s.remove(b)
    asyncio.run(main())


def test_slow_viewer_drops_backlog_and_resumes_at_keyframe():
    async def main():
        s = video.H264Stream("cam")
        v = s.add(asyncio.get_running_loop())
        run_encoder(s, 8)                                             # more than the queue holds, nobody reading
        await asyncio.sleep(0.05)
        assert s.want_key, "a lagging viewer must request a fresh keyframe"
        run_encoder(s, 1, start=8)
        await asyncio.sleep(0.05)
        got = drain(v)
        assert got and got[0][0], "after the backlog is dropped the queue restarts at a keyframe"
        assert len(got) <= 6
        s.remove(v)
    asyncio.run(main())

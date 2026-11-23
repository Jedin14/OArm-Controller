"""H.264 for remote camera viewers (operator PC over the internet).

JPEG frames cost 4–28 Mbit/s per camera; H.264 needs ~0.7–2.5. Frames are
encoded in the capture thread (NVENC on an NVIDIA GPU, else libx264), with zero
frame lag (no B-frames, no lookahead), and sent one access unit per WebSocket
message:  byte 0 = 1 for a keyframe / 0 otherwise, then the Annex-B bytes.
The browser decodes them with WebCodecs.

Viewers that fall behind never see a stale backlog: their queue is dropped and
they resume at the next keyframe, which is requested immediately (also when a
viewer joins), so the picture comes back within a frame or two.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from fractions import Fraction

log = logging.getLogger("oarm_teleop.video")

try:
    import av
    from av.video.frame import PictureType
except Exception:  # pragma: no cover - PyAV missing
    av = None
    PictureType = None

_ENCODER_CHOICE: str | None = None


def available() -> bool:
    return av is not None


def bitrate_for(width: int, height: int, fps: int) -> int:
    """About 0.08 bits per pixel: 640x480@30 ~ 0.75 Mbit/s, 1280x720@30 ~ 2.2 Mbit/s."""
    return int(min(4_000_000, max(400_000, width * height * fps * 0.08)))


def _open(name: str, width: int, height: int, fps: int):
    c = av.CodecContext.create(name, "w")
    c.width, c.height, c.pix_fmt = width, height, "yuv420p"
    c.time_base = Fraction(1, max(1, fps))
    c.framerate = Fraction(max(1, fps), 1)
    c.bit_rate = bitrate_for(width, height, fps)
    c.gop_size = max(1, fps)              # a keyframe every second anyway
    c.max_b_frames = 0
    if name == "h264_nvenc":
        c.options = {"preset": "p1", "tune": "ull", "zerolatency": "1", "delay": "0", "rc": "cbr",
                     "forced-idr": "1", "profile": "baseline"}
    else:
        c.options = {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline", "forced-idr": "1"}
    c.open()
    return c


def open_encoder(width: int, height: int, fps: int):
    """NVENC if it works on this PC, else libx264. Returns (context, name)."""
    global _ENCODER_CHOICE
    order = [_ENCODER_CHOICE] if _ENCODER_CHOICE else ["h264_nvenc", "libx264"]
    last = None
    for name in order:
        try:
            ctx = _open(name, width, height, fps)
            _ENCODER_CHOICE = name
            return ctx, name
        except Exception as e:      # no GPU / no NVENC in this build
            last = e
    raise RuntimeError(f"No H.264 encoder available ({last})")


def codec_string(au: bytes) -> str | None:
    """'avc1.PPCCLL' from the SPS in a keyframe, for WebCodecs."""
    i = 0
    while True:
        i = au.find(b"\x00\x00\x01", i)
        if i < 0 or i + 7 > len(au):
            return None
        if au[i + 3] & 0x1F == 7:
            return "avc1." + au[i + 4:i + 7].hex()
        i += 3


class Viewer:
    """One remote viewer: a small queue that only ever starts at a keyframe."""

    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=6)
        self.need_key = True
        self.sent_config = False


class H264Stream:
    """Per camera: encodes only while someone remote is watching."""

    def __init__(self, name: str):
        self.name = name
        self.viewers: set[Viewer] = set()
        self._lock = threading.Lock()
        self.ctx = None
        self.encoder = ""
        self.size = (0, 0, 0)
        self.want_key = True
        self.codec = None
        self.error = ""
        self.pts = 0

    @property
    def active(self) -> bool:
        return bool(self.viewers)

    def add(self, loop) -> Viewer:
        v = Viewer(loop)
        with self._lock:
            self.viewers.add(v)
            self.want_key = True               # the newcomer starts right away
        return v

    def remove(self, v: Viewer) -> None:
        with self._lock:
            self.viewers.discard(v)
            if not self.viewers:
                self.ctx = None                # free the encoder (GPU session) when nobody watches

    def encode(self, frame_bgr) -> None:
        """Called from the capture thread with each new BGR frame."""
        if not self.viewers or av is None:
            return
        h, w = frame_bgr.shape[:2]
        w2, h2 = w - (w % 2), h - (h % 2)     # yuv420p needs even sizes
        if w2 != w or h2 != h:
            frame_bgr = frame_bgr[:h2, :w2]
        try:
            if self.ctx is None or self.size[:2] != (w2, h2):
                self.ctx, self.encoder = open_encoder(w2, h2, 30)
                self.size = (w2, h2, 30)
                self.want_key = True
                self.error = ""
            f = av.VideoFrame.from_ndarray(frame_bgr, format="bgr24").reformat(format="yuv420p")
            f.pts = self.pts
            self.pts += 1
            if self.want_key:
                f.pict_type = PictureType.I
                self.want_key = False
            packets = self.ctx.encode(f)
        except Exception as e:
            self.error = str(e)
            log.warning("H.264 encode failed for %s: %s", self.name, e)
            self.ctx = None
            return
        for p in packets:
            data = bytes(p)
            key = bool(p.is_keyframe)
            if key and self.codec is None:
                self.codec = codec_string(data)
            for v in list(self.viewers):
                v.loop.call_soon_threadsafe(self._offer, v, key, data)

    def _offer(self, v: Viewer, key: bool, data: bytes) -> None:
        """On the viewer's event loop: newest-only, keyframe-aligned."""
        if v.need_key and not key:
            return
        if v.queue.full():
            # This viewer's link is behind: drop the backlog, restart at a fresh keyframe.
            while not v.queue.empty():
                v.queue.get_nowait()
            v.need_key = True
            self.want_key = True
            if not key:
                return
        v.need_key = False
        v.queue.put_nowait((key, data))

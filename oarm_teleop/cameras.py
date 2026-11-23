"""Camera manager: V4L2 discovery, capture threads, latest-JPEG fan-out."""

from __future__ import annotations

import glob
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

# OpenCV prints a WARN line on every failed open ("can't be used to capture by
# name"). The tile already shows the real reason, so keep the terminal quiet.
os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")
import cv2  # noqa: E402

try:
    cv2.utils.logging.setLogLevel(cv2.utils.logging.LOG_LEVEL_ERROR)
except Exception:
    pass

from .exo import Rate  # noqa: E402
from .video import H264Stream  # noqa: E402
from .procs import device_holders

log = logging.getLogger("oarm_teleop.cameras")

NAME_RE = re.compile(r"^[A-Za-z0-9_\- ]{1,40}$")
LELAB_MAPPINGS = Path.home() / ".config" / "lelab" / "ros_camera_mappings.json"
ROTATIONS = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def _is_url(src: str) -> bool:
    return "://" in src


_SIXTY_HZ = ("America/", "US/", "Canada/", "Brazil/", "Mexico/")
_SIXTY_HZ_ZONES = {"Asia/Seoul", "Asia/Taipei", "Asia/Manila", "Asia/Riyadh", "Pacific/Guam"}


def default_anti_flicker() -> str:
    """Mains frequency for this place, from the system timezone (lights flicker at 2x it)."""
    tz = os.environ.get("TZ", "")
    if not tz:
        try:
            tz = Path("/etc/timezone").read_text().strip()
        except OSError:
            try:
                tz = os.path.realpath("/etc/localtime").split("zoneinfo/")[-1]
            except OSError:
                tz = ""
    return "60" if tz.startswith(_SIXTY_HZ) or tz in _SIXTY_HZ_ZONES else "50"


POWER_LINE = {"off": 0, "50": 1, "60": 2}     # V4L2 power_line_frequency menu


def _dev_path(src: str) -> str:
    return src if src.startswith("/dev/") else f"/dev/video{src}"


def device_formats(path: str) -> dict[str, list[list[int]]]:
    """{fourcc: [[w, h], ...]} from `v4l2-ctl --list-formats-ext` ({} if unavailable)."""
    try:
        out = subprocess.run(["v4l2-ctl", "-d", os.path.realpath(path), "--list-formats-ext"],
                             capture_output=True, text=True, timeout=2).stdout
    except Exception:
        return {}
    fmts: dict[str, list[list[int]]] = {}
    cur = None
    for line in out.splitlines():
        m = re.search(r"\[\d+\]: '([^']+)'", line)
        if m:
            cur = m.group(1).strip()
            fmts.setdefault(cur, [])
            continue
        m = re.search(r"Size: (?:Discrete (\d+)x(\d+)|Stepwise \d+x\d+ - (\d+)x(\d+))", line)
        if m and cur:
            w, h = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
            wh = [int(w), int(h)]
            if wh not in fmts[cur]:
                fmts[cur].append(wh)
    return fmts


def preferred_format(fmts: dict) -> str:
    for f in ("MJPG", "YUYV"):
        if f in fmts:
            return f
    return next(iter(fmts), "AUTO")


def closest_size(sizes: list[list[int]], want: tuple[int, int]) -> list[int] | None:
    if not sizes:
        return None
    if list(want) in sizes:
        return list(want)
    area = want[0] * want[1]
    return min(sizes, key=lambda s: (s[0] * s[1] > area, abs(s[0] * s[1] - area)))


def _usb_parent(path: str) -> str | None:
    node = os.path.basename(os.path.realpath(path))
    try:
        return os.path.dirname(os.path.realpath(f"/sys/class/video4linux/{node}/device"))
    except OSError:
        return None


def _stable_alias(node: str) -> str:
    for link in sorted(glob.glob("/dev/v4l/by-path/*")):
        if os.path.realpath(link) == node:
            return link
    return node


def colour_sibling(path: str, want: tuple[int, int] = (1280, 720)) -> dict | None:
    """The colour stream of the same USB camera (e.g. RealSense depth -> RGB node)."""
    parent = _usb_parent(path)
    if not parent:
        return None
    for sysdir in sorted(glob.glob("/sys/class/video4linux/video*"),
                         key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        node = "/dev/" + os.path.basename(sysdir)
        if node == os.path.realpath(path) or _usb_parent(node) != parent:
            continue
        fmts = device_formats(node)
        if fmts and _kind(list(fmts)) == "color":
            fourcc = preferred_format(fmts)
            size = closest_size(fmts.get(fourcc, []), want) or list(want)
            return {"source": _stable_alias(node), "node": node, "fourcc": fourcc if fourcc in ("MJPG", "YUYV") else "AUTO",
                    "width": size[0], "height": size[1]}
    return None


def depth_only_message(path: str) -> tuple[str, dict | None]:
    sib = colour_sibling(path)
    msg = "This is the camera's depth stream (16-bit Z16), which can't be shown as video."
    if sib:
        msg += f" Use its colour stream instead: {sib['source']}"
    return msg, sib


def validate_spec(spec: dict) -> dict:
    name = str(spec.get("name", "")).strip()
    if not NAME_RE.match(name):
        raise ValueError("Name: 1–40 letters, numbers, spaces, - or _.")
    source = str(spec.get("source", "")).strip()
    if not source:
        raise ValueError("Choose a device or enter a stream URL.")
    if _is_url(source):
        if not re.match(r"^(rtsp|rtsps|http|https|udp|tcp)://", source):
            raise ValueError("Stream URLs must start with rtsp://, http(s)://, udp:// or tcp://.")
    elif not source.isdigit() and not source.startswith("/dev/"):
        raise ValueError("Device must be a /dev path (e.g. /dev/v4l/by-path/…) or an index.")
    out = {
        "name": name,
        "source": source,
        "width": int(spec.get("width") or 640),
        "height": int(spec.get("height") or 480),
        "fps": int(spec.get("fps") or 30),
        "fourcc": str(spec.get("fourcc") or "MJPG").upper()[:4],
        "rotate": int(spec.get("rotate") or 0),
        "mirror": bool(spec.get("mirror", False)),
        "anti_flicker": str(spec.get("anti_flicker") or default_anti_flicker()),
        "enabled": bool(spec.get("enabled", True)),
    }
    if not (16 <= out["width"] <= 4096 and 16 <= out["height"] <= 4096):
        raise ValueError("Resolution out of range.")
    if not 1 <= out["fps"] <= 120:
        raise ValueError("FPS must be 1–120.")
    if out["rotate"] not in (0, 90, 180, 270):
        raise ValueError("Rotation must be 0, 90, 180 or 270.")
    if out["fourcc"] not in ("MJPG", "YUYV", "AUTO"):
        raise ValueError("Format must be MJPG, YUYV or AUTO.")
    if out["anti_flicker"] not in ("50", "60", "off", "camera"):
        raise ValueError("Anti-flicker must be 50, 60, off or camera.")
    return out


class Camera:
    def __init__(self, cid: str, spec: dict):
        self.id = cid
        self.spec = spec
        self.jpeg: bytes | None = None
        self.seq = 0
        self.status = "off"
        self.error = ""
        self.actual = (0, 0)
        self.suggest: dict | None = None    # e.g. the colour stream when a depth node was picked
        self.h264 = H264Stream(spec["name"])  # remote viewers (operator PC); idle otherwise
        self.rate = Rate()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cond = threading.Condition()

    # -------------------------------------------------------------- #

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"cam-{self.spec['name']}")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t:
            t.join(timeout=3)
        self._thread = None
        self.status = "off"
        self.jpeg = None

    def _open(self):
        src = self.spec["source"]
        if _is_url(src):
            cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
        else:
            dev = int(src) if src.isdigit() else src
            cap = cv2.VideoCapture(dev, cv2.CAP_V4L2)
            if cap.isOpened():
                if self.spec["fourcc"] != "AUTO":
                    cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*self.spec["fourcc"]))
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.spec["width"])
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.spec["height"])
                cap.set(cv2.CAP_PROP_FPS, self.spec["fps"])
                self._apply_anti_flicker()
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        return cap

    def _apply_anti_flicker(self) -> None:
        """Match the exposure to the mains so lights don't flicker or band.
        Set after opening (some drivers reset controls on open); skipped when the
        camera has no such control."""
        level = POWER_LINE.get(self.spec.get("anti_flicker", "camera"))
        if level is None:
            return
        dev = os.path.realpath(_dev_path(self.spec["source"]))
        try:
            ctrls = subprocess.run(["v4l2-ctl", "-d", dev, "--list-ctrls"], capture_output=True,
                                   text=True, timeout=2).stdout
            if "power_line_frequency" not in ctrls:
                return
            subprocess.run(["v4l2-ctl", "-d", dev, "-c", f"power_line_frequency={level}"],
                           capture_output=True, timeout=2)
        except Exception:
            pass

    def _explain_open_failure(self) -> tuple[str, str]:
        src = self.spec["source"]
        if _is_url(src):
            return "error", "Could not open the stream URL."
        path = src if src.startswith("/dev/") else f"/dev/video{src}"
        if not os.path.exists(path):
            return "missing", f"{path} not found — is the camera plugged in?"
        holders = device_holders(path)
        if holders:
            who = ", ".join(f"{h['name']} (pid {h['pid']})" for h in holders[:2])
            return "busy", f"In use by {who}. V4L2 cameras can only be opened by one program."
        if not os.access(path, os.R_OK | os.W_OK):
            return "error", f"No permission for {path}. Add your user to the 'video' group."
        return "busy", "Could not open the device. It may be held by another program (e.g. leLab or a ROS camera node)."

    def _run(self) -> None:
        quality = [cv2.IMWRITE_JPEG_QUALITY, 80]
        self.suggest = None
        src = self.spec["source"]
        if not _is_url(src) and os.path.exists(_dev_path(src)):
            fmts = device_formats(_dev_path(src))
            if fmts and _kind(list(fmts)) == "depth":
                # OpenCV cannot open depth-only nodes at all; don't retry forever.
                self.error, self.suggest = depth_only_message(_dev_path(src))
                self.status = "unsupported"
                return
        backoff = 2.0
        while not self._stop.is_set():
            self.status = "starting"
            cap = self._open()
            if not cap.isOpened():
                self.status, self.error = self._explain_open_failure()
                cap.release()
                self._stop.wait(backoff)
                backoff = min(backoff * 1.6, 15.0)   # unplugged/busy: don't hammer the device
                continue
            backoff = 2.0
            self.error = ""
            fails = 0
            try:
                while not self._stop.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        fails += 1
                        if fails > 15:
                            self.status, self.error = "error", "Camera stopped delivering frames; reconnecting…"
                            break
                        time.sleep(0.02)
                        continue
                    fails = 0
                    if frame.ndim == 2:
                        frame = cv2.cvtColor(frame, cv2.COLOR_GRAY2BGR)
                    r = self.spec["rotate"]
                    if r in ROTATIONS:
                        frame = cv2.rotate(frame, ROTATIONS[r])
                    if self.spec["mirror"]:
                        frame = cv2.flip(frame, 1)
                    if self.h264.active:
                        self.h264.encode(frame)
                    ok, buf = cv2.imencode(".jpg", frame, quality)
                    if not ok:
                        continue
                    with self._cond:
                        self.jpeg = buf.tobytes()
                        self.seq += 1
                        self._cond.notify_all()
                    self.actual = (frame.shape[1], frame.shape[0])
                    self.rate.hit()
                    self.status = "live"
            finally:
                cap.release()
            self._stop.wait(1.0)
        self.status = "off"

    def wait_frame(self, last_seq: int, timeout: float = 1.0) -> tuple[int, bytes | None]:
        """Block (in a worker thread) until a frame newer than last_seq exists."""
        with self._cond:
            if self.seq == last_seq:
                self._cond.wait(timeout)
            return self.seq, self.jpeg

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            **self.spec,
            "status": self.status if self.spec["enabled"] else "off",
            "error": self.error,
            "suggest": self.suggest,
            "fps_actual": self.rate.hz,
            "actual_width": self.actual[0],
            "actual_height": self.actual[1],
        }


class CameraManager:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cams: dict[str, Camera] = {}
        self._lock = threading.Lock()
        for spec in cfg.get("cameras") or []:
            cid = spec.get("id") or uuid.uuid4().hex[:8]
            try:
                clean = validate_spec(spec)
            except ValueError:
                continue
            self.cams[cid] = Camera(cid, clean)

    def start_all(self) -> None:
        for cam in self.cams.values():
            if cam.spec["enabled"]:
                cam.start()

    def stop_all(self) -> None:
        for cam in self.cams.values():
            cam.stop()

    def _persist(self) -> None:
        self.cfg.set("cameras", [{"id": c.id, **c.spec} for c in self.cams.values()])

    def list(self) -> list[dict]:
        return [c.snapshot() for c in self.cams.values()]

    def get(self, cid: str) -> Camera:
        if cid not in self.cams:
            raise KeyError(cid)
        return self.cams[cid]

    @staticmethod
    def _check_viewable(source: str) -> None:
        if _is_url(source) or not os.path.exists(_dev_path(source)):
            return
        fmts = device_formats(_dev_path(source))
        if fmts and _kind(list(fmts)) == "depth":
            raise ValueError(depth_only_message(_dev_path(source))[0])

    def add(self, spec: dict) -> dict:
        clean = validate_spec(spec)
        self._check_viewable(clean["source"])
        with self._lock:
            if any(c.spec["name"] == clean["name"] for c in self.cams.values()):
                raise ValueError(f"A camera named “{clean['name']}” already exists.")
            src_real = _real(clean["source"])
            for c in self.cams.values():
                if src_real and _real(c.spec["source"]) == src_real:
                    raise ValueError(f"That device is already added as “{c.spec['name']}”.")
            cid = uuid.uuid4().hex[:8]
            cam = Camera(cid, clean)
            self.cams[cid] = cam
            self._persist()
        if clean["enabled"]:
            cam.start()
        return cam.snapshot()

    def update(self, cid: str, spec: dict) -> dict:
        cam = self.get(cid)
        merged = validate_spec({**cam.spec, **spec})
        if merged["source"] != cam.spec["source"]:
            self._check_viewable(merged["source"])
        with self._lock:
            for c in self.cams.values():
                if c.id != cid and c.spec["name"] == merged["name"]:
                    raise ValueError(f"A camera named “{merged['name']}” already exists.")
            capture_changed = any(merged[k] != cam.spec.get(k) for k in
                                  ("source", "width", "height", "fps", "fourcc", "rotate", "mirror", "anti_flicker"))
            enabled_changed = merged["enabled"] != cam.spec["enabled"]
            cam.spec = merged
            self._persist()
        if capture_changed or enabled_changed:
            cam.stop()
            if merged["enabled"]:
                cam.start()
        return cam.snapshot()

    def remove(self, cid: str) -> None:
        cam = self.get(cid)
        cam.stop()
        with self._lock:
            self.cams.pop(cid, None)
            self._persist()


def _real(src: str) -> str:
    if _is_url(src):
        return src
    path = src if src.startswith("/dev/") else f"/dev/video{src}"
    try:
        return os.path.realpath(path)
    except OSError:
        return path


def _kind(fmts: list[str]) -> str:
    f = {x.strip() for x in fmts}
    if f <= {"Z16", "INVZ", "INZI", "Y16"}:
        return "depth"
    if f & {"Y8I", "Y12I"} or (f & {"GREY", "Y8"} and not f & {"MJPG", "YUYV", "RGB3", "BGR3"}):
        return "ir"
    return "color"


def _pretty(name: str) -> str:
    n = re.sub(r"\((R|TM)\)", "", name).strip()
    if "realsense" in n.lower():
        return "Intel RealSense"
    n = n.split(":")[0].strip()
    return n or "Camera"


def discover(configured: list[dict]) -> dict:
    """Enumerate V4L2 capture nodes with their stable aliases."""
    aliases: dict[str, dict[str, list[str]]] = {}
    for kind, pattern in (("by_path", "/dev/v4l/by-path/*"), ("by_id", "/dev/v4l/by-id/*")):
        for link in sorted(glob.glob(pattern)):
            aliases.setdefault(os.path.realpath(link), {}).setdefault(kind, []).append(link)
    # Named symlinks like /dev/left_camera from setup_cameras.sh
    for link in glob.glob("/dev/*"):
        if os.path.islink(link) and not link.startswith("/dev/v4l"):
            target = os.path.realpath(link)
            if re.match(r"^/dev/video\d+$", target):
                aliases.setdefault(target, {}).setdefault("named", []).append(link)

    used = {_real(c["source"]): c["name"] for c in configured}
    devices = []
    for sysdir in sorted(glob.glob("/sys/class/video4linux/video*"),
                         key=lambda p: int(re.sub(r"\D", "", os.path.basename(p)) or 0)):
        node = "/dev/" + os.path.basename(sysdir)
        try:
            name = Path(sysdir, "name").read_text().strip()
            index = int(Path(sysdir, "index").read_text().strip())
        except (OSError, ValueError):
            name, index = "", 0
        fmts_ext = device_formats(node)
        fmts = list(fmts_ext)
        if not fmts:
            continue  # metadata node, not a capture stream
        pref = preferred_format(fmts_ext)
        al = aliases.get(node, {})
        stable = (al.get("named") or al.get("by_path") or [node])[0]
        devices.append({
            "node": node,
            "name": name,
            "index": index,
            "formats": fmts,
            "kind": _kind(fmts),
            "preferred_format": pref,
            "sizes": sorted(fmts_ext.get(pref, []), key=lambda s: s[0] * s[1]),
            "label": _pretty(name),
            "named": al.get("named", []),
            "by_path": al.get("by_path", []),
            "by_id": al.get("by_id", []),
            "suggested_source": stable,
            "added_as": used.get(os.path.realpath(node)),
            "holders": device_holders(node),
        })

    lelab = []
    if LELAB_MAPPINGS.is_file():
        try:
            for m in json.loads(LELAB_MAPPINGS.read_text()):
                src = str(m.get("device_index", ""))
                lelab.append({"name": m.get("name"), "source": src, "width": m.get("width"),
                              "height": m.get("height"), "fps": m.get("fps"),
                              "present": os.path.exists(src) if src.startswith("/dev/") else True,
                              "added_as": used.get(_real(src))})
        except Exception:
            pass
    return {"devices": devices, "lelab": lelab, "anti_flicker_default": default_anti_flicker()}

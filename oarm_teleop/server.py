"""OArm Teleop web server."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from . import video
from .cameras import CameraManager, discover
from .config import Config
from .exo import ExoHub, list_ports
from .pipeline import Pipeline
from .procs import can_interfaces, lan_ip
from .remote import UDP_PORT, key_from_token, start_robot_link
from .ros_link import RosLink
from .vacuum import VacuumLink

log = logging.getLogger("oarm_teleop")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"


class Hub:
    """Shared state + broadcast to UI websockets."""

    def __init__(self) -> None:
        self.cfg = Config()
        self.clients: set[WebSocket] = set()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.exo = ExoHub(self.cfg, self.notify)
        self.vacuum = VacuumLink(self.notify)          # .ros is set once RosLink exists
        self.exo.vacuum = self.vacuum
        self.pipeline = Pipeline(self.cfg, lambda lines: None)
        self.ros = RosLink()
        self.vacuum.ros = self.ros
        self.cams = CameraManager(self.cfg)
        self.can: list[dict] = []
        self.ui_port = 8100
        self.ui_host = "127.0.0.1"
        self.lan_ip = lan_ip()
        self._events: list[dict] = []
        self._bridge_was_up = False
        self._ws_was_up = False
        # "local": everything on this PC. "robot": the exoskeleton is on a remote
        # operator PC that sends frames by UDP over the tunnel.
        self.role = "local"
        self.udp_port = UDP_PORT
        self.robot_link = None
        self.token = self.cfg.get("remote", "token") or ""
        if not self.token:
            self.token = secrets.token_urlsafe(9)
            self.cfg.update({"remote": {"token": self.token}})

    @property
    def auth_required(self) -> bool:
        """Anything that can be reached from another machine needs the pairing token."""
        return self.ui_host not in ("127.0.0.1", "localhost", "::1")

    def notify(self, level: str, message: str) -> None:
        self._events.append({"level": level, "message": message, "ts": time.time()})

    def state(self) -> dict:
        return {
            "version": __version__,
            "role": self.role,
            "remote": self.robot_link.snapshot() if self.robot_link else None,
            "exo": self.exo.snapshot(),
            "robot": self.ros.snapshot(),
            "pipeline": self.pipeline.snapshot(),
            "cameras": self.cams.list(),
            "tool": {"left": self.exo.left_tool},
            "vacuum": self.vacuum.snapshot(),
            "can": self.can,
        }

    async def broadcast(self, msg: dict) -> None:
        if not self.clients:
            return
        data = json.dumps(msg, separators=(",", ":"))
        dead = []
        for ws in list(self.clients):
            try:
                await asyncio.wait_for(ws.send_text(data), timeout=0.5)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.discard(ws)

    async def tick_fast(self) -> None:
        """~30 Hz UI state + log lines + toasts (the 3D view eases between updates)."""
        while True:
            await asyncio.sleep(1 / 30)
            try:
                reason = self.exo.watchdog()
                if reason:
                    await self.exo.stop_forwarding(reason)
                lines = self.pipeline.drain_pending()
                if lines:
                    await self.broadcast({"t": "log", "lines": lines})
                if self._events:
                    events, self._events = self._events, []
                    for e in events:
                        await self.broadcast({"t": "event", **e})
                await self.broadcast({"t": "state", **self.state()})
            except Exception:
                log.exception("tick_fast")

    async def tick_slow(self) -> None:
        """~1 Hz: process table, CAN, safety interlocks."""
        n = 0
        while True:
            try:
                await asyncio.to_thread(self.pipeline.refresh)
                if n % 2 == 0:
                    self.can = await asyncio.to_thread(can_interfaces)
                bridge_up = self.pipeline.components.get("bridge", {}).get("up", False)
                if bridge_up != self._bridge_was_up:
                    # A fresh bridge starts unlocked (following the exoskeleton).
                    self.ros.reset_lock_state(False if bridge_up else None)
                    self._bridge_was_up = bridge_up
                if self.exo.forwarding and not self.pipeline.ws_listening:
                    await self.exo.stop_forwarding("Teleop node went away — forwarding stopped.")
                if self.pipeline.ws_listening and not self._ws_was_up:
                    self.exo.clear_error()   # node is back; stale "not reachable" no longer applies
                self._ws_was_up = self.pipeline.ws_listening
            except Exception:
                log.exception("tick_slow")
            n += 1
            await asyncio.sleep(1.0)


H = Hub()


@asynccontextmanager
async def lifespan(app: FastAPI):
    H.loop = asyncio.get_running_loop()
    H.exo.attach(H.loop)
    H.ros.start()
    H.cams.start_all()
    exo_note = ""
    udp_transport = None
    if H.role == "robot":
        # Frames come from the operator PC; the local USB port is not used.
        H.exo.source = "remote"
        udp_transport, H.robot_link = await start_robot_link(
            H.ui_host, H.udp_port, key_from_token(H.token), H.exo.on_frame)
        H.exo.remote_link = H.robot_link
        exo_note = f"from the operator PC (UDP {H.ui_host}:{H.udp_port})"
    elif H.cfg.get("exo", "autoconnect", default=True):
        try:
            port = H.exo.connect_usb()
            for _ in range(20):   # let the reader thread report whether the port opened
                if H.exo.usb_status in ("connected", "error"):
                    break
                await asyncio.sleep(0.05)
            exo_note = (f"connected on {port}" if H.exo.usb_status == "connected"
                        else H.exo.usb_error or f"opening {port}…")
        except Exception as e:
            exo_note = f"not connected — {e}"
    if H.exo.left_tool == "vacuum":
        H.vacuum.start(H.cfg.get("vacuum", "port") or "auto")
    tasks = [asyncio.create_task(H.tick_fast()), asyncio.create_task(H.tick_slow())]
    _print_banner(exo_note)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        await H.exo.shutdown()
        if udp_transport is not None:
            udp_transport.close()
        # The robot stack runs in its own session, so it outlives this process
        # unless stopped. Simulation: stop it with the console. Real hardware:
        # leave it holding the arms (stopping disables the motors and they can
        # drop); the next console session finds it and can stop it.
        if H.pipeline.stack_alive():
            if (H.pipeline.stack or {}).get("mode") == "real":
                print("\n  Robot stack (REAL hardware) left running so the arms keep holding."
                      "\n  Start OArm Teleop again to stop it from the page.", flush=True)
            else:
                print("\n  Stopping the simulation robot stack ...", flush=True)
                await asyncio.to_thread(H.pipeline.stop)
        print("\n  OArm Teleop stopped.", flush=True)
        await asyncio.to_thread(H.vacuum.stop)      # the relay keeps its state
        await asyncio.to_thread(H.cams.stop_all)
        H.ros.shutdown()


def _print_banner(exo_note: str) -> None:
    """One readable startup summary instead of server logs."""
    ok, no = "\033[32m✓\033[0m", "\033[33m•\033[0m"
    built = H.pipeline.built()
    H.pipeline.refresh()
    snap = H.pipeline.snapshot()
    cams = H.cams.list()
    url = f"http://127.0.0.1:{H.ui_port}" if H.ui_host in ("127.0.0.1", "localhost", "0.0.0.0") else f"http://{H.ui_host}:{H.ui_port}"
    lines = [
        "",
        f"  \033[1mOArm Teleop {__version__}\033[0m is running",
        "",
        f"    Open   \033[1;36m{url}\033[0m",
    ]
    if H.ui_host == "0.0.0.0":
        lines.append(f"    LAN    \033[1;36mhttp://{H.lan_ip}:{H.ui_port}/?token={H.token}\033[0m")
    if H.role == "robot":
        lines += [
            "",
            "    \033[1mRobot PC\033[0m — waiting for the operator PC. On the operator PC run:",
            f"      ./run.sh --operator {H.ui_host} --token {H.token}",
        ]
    elif H.auth_required:
        lines.append(f"    Pairing code: {H.token}   (other machines need it; this PC does not)")
    lines += [
        "",
        f"    {ok if H.ros.available else no} ROS 2        {'connected' if H.ros.available else H.ros.error}",
        f"    {ok if built else no} Robot stack  {'built (robot/install)' if built else 'not built — click Build in the page, or run robot/build.sh'}"
        + (f" · running ({snap['mode']}, started earlier — stop it from the page)" if snap["adopted"] else ""),
        f"    {ok if ('connected on' in exo_note or H.role == 'robot') else no} Exoskeleton  {exo_note or 'auto-connect off'}",
        f"    {ok if cams else no} Cameras      {len(cams) if cams else 'none yet — add them in the page'}",
        *([f"    {no} Another robot stack is running: "
            + ", ".join(f"{f['label']} (pid {f['pid']}, {f['where']})" for f in snap["foreign"])
            + " — Start pipeline stays off until it is stopped."] if snap["foreign"] else []),
        f"    {ok} Left tool    {'vacuum (left trigger = pump)' if H.exo.left_tool == 'vacuum' else 'gripper'}",
        "",
        "  Ctrl+C to stop.",
        "",
    ]
    print("\n".join(lines), flush=True)


app = FastAPI(title="OArm Teleop", version=__version__, lifespan=lifespan)
REMOTE_MAX_JOINT_SPEED = 1.0      # rad/s, bridge slew limit when operated over the internet


def fail(e: Exception, code: int = 400) -> HTTPException:
    return HTTPException(status_code=code, detail=str(e))


# --------------------------------------------------------------------------- #
# State / config
# --------------------------------------------------------------------------- #

@app.get("/api/state")
def get_state() -> dict:
    return H.state()


@app.get("/api/config")
def get_config() -> dict:
    return H.cfg.get()


class ConfigPatch(BaseModel):
    vacuum_port: str | None = None
    teleop_target: str | None = None
    launch: dict[str, Any] | None = None


@app.put("/api/config")
def put_config(p: ConfigPatch) -> dict:
    patch: dict[str, Any] = {}
    if p.vacuum_port is not None:
        vp = p.vacuum_port.strip() or "auto"
        if vp != "auto" and not vp.startswith("/dev/"):
            raise fail(ValueError("Vacuum port must be 'auto' or a /dev path"))
        patch["vacuum"] = {"port": vp}
        if H.exo.left_tool == "vacuum" and vp != H.vacuum.port_setting:
            H.vacuum.start(vp)
    if p.teleop_target is not None:
        t = p.teleop_target.strip()
        if t and not t.startswith(("ws://", "wss://")):
            raise fail(ValueError("Teleop address must start with ws:// or wss://"))
        patch["exo"] = {"target": t}
    if p.launch is not None:
        allowed = set(H.cfg.get("launch").keys())
        patch["launch"] = {k: v for k, v in p.launch.items() if k in allowed}
    return H.cfg.update(patch)


# --------------------------------------------------------------------------- #
# Exoskeleton
# --------------------------------------------------------------------------- #

@app.get("/api/exo/ports")
def exo_ports() -> list[dict]:
    return list_ports()


class PortReq(BaseModel):
    port: str | None = None


@app.post("/api/exo/connect")
def exo_connect(r: PortReq) -> dict:
    try:
        if r.port:
            H.cfg.update({"exo": {"port": r.port}})
        port = H.exo.connect_usb(r.port)
        return {"port": port}
    except Exception as e:
        raise fail(e)


@app.post("/api/exo/disconnect")
async def exo_disconnect() -> dict:
    await H.exo.stop_forwarding()
    H.exo.disconnect_usb()
    return {"ok": True}


@app.post("/api/exo/forward/start")
async def forward_start() -> dict:
    try:
        await H.exo.start_forwarding()
    except Exception as e:
        raise fail(e, 409)
    return {"forwarding": True}


@app.post("/api/exo/forward/stop")
async def forward_stop() -> dict:
    await H.exo.stop_forwarding()
    return {"forwarding": False}


# --------------------------------------------------------------------------- #
# Robot
# --------------------------------------------------------------------------- #

class ToolReq(BaseModel):
    left: str


@app.post("/api/tool")
async def set_tool(r: ToolReq) -> dict:
    if r.left == H.exo.left_tool:
        return {"left": r.left}
    if r.left == "gripper" and H.vacuum.want:
        raise fail(RuntimeError("The vacuum is on. Turn it off first, so nothing held is dropped by surprise."), 409)
    try:
        H.exo.set_left_tool(r.left)
    except ValueError as e:
        raise fail(e)
    if r.left == "vacuum":
        H.vacuum.start(H.cfg.get("vacuum", "port") or "auto")
    else:
        await asyncio.to_thread(H.vacuum.stop)
    return {"left": r.left}


class VacuumReq(BaseModel):
    on: bool


@app.post("/api/vacuum")
def set_vacuum(r: VacuumReq) -> dict:
    if H.exo.left_tool != "vacuum":
        raise fail(RuntimeError("Switch the left tool to Vacuum first."), 409)
    H.vacuum.set(r.on, "button")
    return {"on": r.on}


class LockReq(BaseModel):
    side: str
    locked: bool


@app.post("/api/robot/lock")
def robot_lock(r: LockReq) -> dict:
    try:
        H.ros.set_lock(r.side, r.locked)
    except Exception as e:
        raise fail(e, 409)
    return {"side": r.side, "locked": r.locked}


@app.post("/api/robot/home")
def robot_home() -> dict:
    try:
        H.ros.home_all()
    except Exception as e:
        raise fail(e, 409)
    return {"ok": True}


# --------------------------------------------------------------------------- #
# Pipeline
# --------------------------------------------------------------------------- #

class StartReq(BaseModel):
    launch: dict[str, Any] | None = None


@app.post("/api/pipeline/build")
def pipeline_build() -> dict:
    try:
        H.pipeline.build()
    except Exception as e:
        raise fail(e)
    return {"building": True}


@app.post("/api/pipeline/start")
def pipeline_start(r: StartReq) -> dict:
    opts = H.cfg.get("launch")
    if r.launch:
        allowed = set(opts.keys())
        opts.update({k: v for k, v in r.launch.items() if k in allowed})
    run_opts = dict(opts)
    if H.role == "robot":
        # The operator sees the arm one network trip late: cap joint speed.
        run_opts["joint_speed"] = min(float(opts.get("joint_speed") or 1.8), REMOTE_MAX_JOINT_SPEED)
    try:
        args = H.pipeline.start(run_opts)
    except Exception as e:
        raise fail(e)
    H.cfg.update({"launch": opts})
    return {"args": args}


class StopReq(BaseModel):
    home_first: bool = False


@app.post("/api/pipeline/stop")
async def pipeline_stop(r: StopReq) -> dict:
    await H.exo.stop_forwarding()
    homed = False
    if r.home_first:
        try:
            H.ros.home_all()
            homed = True
            await asyncio.sleep(3.0)   # bridge homing profile is ~1–2 s
        except Exception as e:
            H.notify("warn", f"Could not home before stopping: {e}")
    await asyncio.to_thread(H.pipeline.stop)
    return {"homed": homed}


@app.get("/api/pipeline/log")
def pipeline_log(step: str = "", lines: int = 400) -> dict:
    lines = max(10, min(lines, 3000))
    if not step:
        return {"step": "", "lines": list(H.pipeline.lines)[-lines:]}
    try:
        return {"step": step, "lines": H.pipeline.component_log(step, lines)}
    except KeyError:
        raise fail(KeyError(f"Unknown step {step}"), 404)


# --------------------------------------------------------------------------- #
# Cameras
# --------------------------------------------------------------------------- #

@app.get("/api/cameras")
def cameras() -> list[dict]:
    return H.cams.list()


@app.get("/api/cameras/discover")
async def cameras_discover() -> dict:
    return await asyncio.to_thread(discover, H.cams.list())


@app.post("/api/cameras")
def camera_add(spec: dict) -> dict:
    try:
        return H.cams.add(spec)
    except ValueError as e:
        raise fail(e)


@app.put("/api/cameras/{cid}")
async def camera_update(cid: str, spec: dict) -> dict:
    try:
        return await asyncio.to_thread(H.cams.update, cid, spec)
    except KeyError:
        raise fail(KeyError("No such camera"), 404)
    except ValueError as e:
        raise fail(e)


@app.delete("/api/cameras/{cid}")
async def camera_remove(cid: str) -> dict:
    try:
        await asyncio.to_thread(H.cams.remove, cid)
    except KeyError:
        raise fail(KeyError("No such camera"), 404)
    return {"ok": True}


@app.get("/api/cameras/{cid}/snapshot.jpg")
def camera_snapshot(cid: str) -> Response:
    try:
        cam = H.cams.get(cid)
    except KeyError:
        raise fail(KeyError("No such camera"), 404)
    if not cam.jpeg:
        raise fail(RuntimeError("No frame yet"), 503)
    return Response(cam.jpeg, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.get("/api/cameras/{cid}/mjpeg")
async def camera_mjpeg(cid: str) -> StreamingResponse:
    """Plain MJPEG stream, handy for VLC or another tab."""
    try:
        cam = H.cams.get(cid)
    except KeyError:
        raise fail(KeyError("No such camera"), 404)

    async def gen():
        last = -1
        while True:
            if cam.seq != last and cam.jpeg:
                last, jpg = cam.seq, cam.jpeg
                yield b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: " + str(len(jpg)).encode() + b"\r\n\r\n" + jpg + b"\r\n"
            await asyncio.sleep(0.008)

    return StreamingResponse(gen(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


async def _camera_h264(ws: WebSocket, cam, cid: str) -> None:
    """H.264 for a remote viewer: a 'config' text message, then one access unit per
    binary message (byte 0: 1 = keyframe)."""
    if not video.available():
        await ws.send_text(json.dumps({"type": "error", "message": "H.264 needs PyAV (pip install av)"}))
        await ws.close()
        return
    v = cam.h264.add(asyncio.get_running_loop())

    async def push() -> None:
        codec = None
        while cid in H.cams.cams:
            try:
                key, data = await asyncio.wait_for(v.queue.get(), 3.0)
            except asyncio.TimeoutError:
                if cam.h264.error:
                    await ws.send_text(json.dumps({"type": "error", "message": cam.h264.error}))
                    return
                continue
            if key:
                c = video.codec_string(data)
                if c and c != codec:
                    codec = c
                    await ws.send_text(json.dumps({"type": "config", "codec": c, "encoder": cam.h264.encoder}))
            await ws.send_bytes((b"\x01" if key else b"\x00") + data)

    async def until_closed() -> None:
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if msg.get("text") == "key":        # the viewer's decoder needs a fresh start
                cam.h264.want_key = True

    try:
        await _first_done(push(), until_closed())
    finally:
        cam.h264.remove(v)


async def _first_done(*coros) -> None:
    """Run until any of the coroutines finishes (or fails), then cancel the rest."""
    tasks = [asyncio.ensure_future(c) for c in coros]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except BaseException:
                pass


@app.websocket("/ws/camera/{cid}")
async def camera_ws(ws: WebSocket, cid: str) -> None:
    """Latest-frame JPEG push. One socket per tile avoids the browser's 6-connection HTTP limit."""
    if not await ws_authorized(ws):
        return
    await ws.accept()
    try:
        cam = H.cams.get(cid)
    except KeyError:
        await ws.close(code=4404)
        return
    if ws.query_params.get("codec") == "h264":
        await _camera_h264(ws, cam, cid)
        return

    async def push() -> None:
        last = -1
        while cid in H.cams.cams:
            if cam.seq != last and cam.jpeg:
                last, jpg = cam.seq, cam.jpeg
                await ws.send_bytes(jpg)   # awaiting = backpressure; stale frames are skipped
            else:
                await asyncio.sleep(0.008)

    async def until_closed() -> None:
        # A camera with no new frames never sends, so it would never notice the
        # viewer leaving (and would hold up shutdown): listen for the close.
        while True:
            if (await ws.receive()).get("type") == "websocket.disconnect":
                return

    await _first_done(push(), until_closed())


# --------------------------------------------------------------------------- #
# Live UI socket + static
# --------------------------------------------------------------------------- #

@app.websocket("/ws")
async def ui_ws(ws: WebSocket) -> None:
    if not await ws_authorized(ws):
        return
    await ws.accept()
    H.clients.add(ws)
    try:
        await ws.send_text(json.dumps({"t": "hello", "config": H.cfg.get(),
                                       "log": list(H.pipeline.lines)[-400:], **H.state()}))
        while True:
            await ws.receive_text()   # client sends pings only
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        H.clients.discard(ws)


def _is_local(host: str | None) -> bool:
    return bool(host) and (host.startswith("127.") or host in ("::1", "localhost"))


def authorized(host, headers, cookies, query) -> bool:
    if not H.auth_required or _is_local(host):
        return True
    tok = headers.get("x-oarm-token") or cookies.get("oarm_token") or query.get("token") or ""
    return bool(tok) and hmac.compare_digest(tok, H.token)


PAIR_PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1">
<title>OArm Teleop</title><style>body{font:15px system-ui;display:grid;place-items:center;min-height:90vh;
margin:0;background:#f5f5f7;color:#1d1d1f}form{background:#fff;padding:28px;border-radius:18px;
box-shadow:0 4px 20px #0001;display:grid;gap:12px;width:min(340px,90vw)}input{font:inherit;padding:10px 12px;
border-radius:10px;border:1px solid #ccc}button{font:inherit;padding:10px;border:0;border-radius:999px;
background:#0071e3;color:#fff;font-weight:600}@media(prefers-color-scheme:dark){body{background:#000;color:#f5f5f7}
form{background:#1c1c1e}input{background:#2c2c2e;color:#f5f5f7;border-color:#444}}</style>
<form method=get action="/"><b>OArm Teleop</b><span>Enter the pairing code shown in the robot PC's terminal.</span>
<input name=token autocomplete=off autofocus placeholder="Pairing code"><button>Continue</button></form>"""


@app.middleware("http")
async def require_token(request, call_next):
    host = request.client.host if request.client else None
    if not authorized(host, request.headers, request.cookies, request.query_params):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "Pairing code required."}, status_code=401)
        return HTMLResponse(PAIR_PAGE, status_code=401)
    resp = await call_next(request)
    if request.query_params.get("token") and hmac.compare_digest(request.query_params["token"], H.token):
        resp.set_cookie("oarm_token", H.token, httponly=True, samesite="strict", max_age=30 * 86400)
    return resp


async def ws_authorized(ws: WebSocket) -> bool:
    host = ws.client.host if ws.client else None
    if authorized(host, ws.headers, ws.cookies, ws.query_params):
        return True
    await ws.close(code=4401)
    return False


@app.middleware("http")
async def revalidate_code(request, call_next):
    """Browsers must re-check page code on every load so an update is never half-applied.
    (3D models keep normal caching; they are large and rarely change.)"""
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=WEB_DIR), name="web")


@app.exception_handler(Exception)
async def unhandled(_req, exc: Exception) -> JSONResponse:
    log.exception("unhandled error")
    return JSONResponse({"detail": str(exc)}, status_code=500)

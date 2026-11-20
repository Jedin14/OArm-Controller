"""OArm Teleop web server."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import __version__
from .cameras import CameraManager, discover
from .config import Config
from .exo import ExoHub, list_ports
from .pipeline import Pipeline
from .procs import can_interfaces, lan_ip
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

    def notify(self, level: str, message: str) -> None:
        self._events.append({"level": level, "message": message, "ts": time.time()})

    def state(self) -> dict:
        return {
            "version": __version__,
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
    if H.cfg.get("exo", "autoconnect", default=True):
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
        lines.append(f"    LAN    \033[1;36mhttp://{H.lan_ip}:{H.ui_port}\033[0m   (no login — trusted network only)")
    lines += [
        "",
        f"    {ok if H.ros.available else no} ROS 2        {'connected' if H.ros.available else H.ros.error}",
        f"    {ok if built else no} Robot stack  {'built (robot/install)' if built else 'not built — click Build in the page, or run robot/build.sh'}"
        + (f" · running ({snap['mode']}, started earlier — stop it from the page)" if snap["adopted"] else ""),
        f"    {ok if 'connected on' in exo_note else no} Exoskeleton  {exo_note or 'auto-connect off'}",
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
    try:
        args = H.pipeline.start(opts)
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


@app.websocket("/ws/camera/{cid}")
async def camera_ws(ws: WebSocket, cid: str) -> None:
    """Latest-frame JPEG push. One socket per tile avoids the browser's 6-connection HTTP limit."""
    await ws.accept()
    try:
        cam = H.cams.get(cid)
    except KeyError:
        await ws.close(code=4404)
        return
    last = -1
    try:
        while True:
            if cam.seq != last and cam.jpeg:
                last, jpg = cam.seq, cam.jpeg
                await ws.send_bytes(jpg)   # awaiting = backpressure; stale frames are skipped
            else:
                await asyncio.sleep(0.008)
            if cid not in H.cams.cams:
                break
    except (WebSocketDisconnect, RuntimeError):
        pass


# --------------------------------------------------------------------------- #
# Live UI socket + static
# --------------------------------------------------------------------------- #

@app.websocket("/ws")
async def ui_ws(ws: WebSocket) -> None:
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

"""Operator console: the exoskeleton is on this PC, the robot is at another site.

  * reads the exoskeleton over USB here, so its 3D model, switches and the Stop
    key react instantly — no network in that loop;
  * streams frames to the robot PC over UDP (remote.OperatorLink);
  * everything else — arms, pipeline, cameras, tool, vacuum, Start/Stop — lives on
    the robot console and is proxied with the pairing token, so the browser here
    opens one page: http://127.0.0.1:8100.

Safety does not depend on this side: if this PC or the internet goes away, the
robot console's watchdog holds and then stops the arms by itself.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from websockets.asyncio.client import connect as ws_connect

from . import __version__
from .config import Config
from .exo import ExoHub, list_ports
from .remote import UDP_PORT, key_from_token, start_operator_link

log = logging.getLogger("oarm_teleop.operator")
WEB_DIR = Path(__file__).resolve().parent.parent / "web"
LOCAL_API = {"/api/exo/ports", "/api/exo/connect", "/api/exo/disconnect"}


def _stub_robot_state() -> dict:
    """The robot side's state shape, used while the robot PC is unreachable."""
    arm = {"pos": [None] * 7, "grip": None, "cmd": None, "cmd_hz": 0.0, "locked": None}
    return {
        "version": __version__,
        "remote": None,
        "exo": {"forwarding": False, "forward_for": 0, "target": "", "out_connected": False, "tx_hz": 0.0,
                "dropped": 0, "error": "", "stalled": False, "left_tool": "gripper", "source": "remote"},
        "robot": {"available": False, "error": "Robot PC unreachable", "js_hz": 0.0, "streaming": False,
                  "bridge_listening": False, "arms": {"left": dict(arm), "right": dict(arm)}},
        "pipeline": {"built": True, "running": False, "building": False, "adopted": False, "foreign": [],
                     "external": False, "phase": "unreachable", "mode": "", "args": [], "uptime": 0,
                     "exit_code": None, "steps": [], "components": {}, "ws_listening": False, "ws_port": 0},
        "cameras": [],
        "tool": {"left": "gripper"},
        "vacuum": {"running": False, "connected": False, "transport": "", "port": "", "port_setting": "auto",
                   "on": False, "known": False, "error": "", "esp32": ""},
        "can": [],
    }


class Operator:
    def __init__(self, robot: str, token: str):
        self.cfg = Config()
        host, _, port = robot.partition(":")
        self.robot_host = host
        self.robot_port = int(port or 8100)
        self.base = f"http://{host}:{self.robot_port}"
        self.ws_base = f"ws://{host}:{self.robot_port}"
        self.token = token
        self.headers = {"X-OArm-Token": token}
        self.clients: set[WebSocket] = set()
        self.exo = ExoHub(self.cfg, self.notify)
        self.link = None
        self.robot_state: dict | None = None
        self.robot_config: dict | None = None
        self.robot_log: list[str] = []
        self.upstream = False
        self.upstream_error = ""
        self._events: list[dict] = []
        self.http: httpx.AsyncClient | None = None

    def notify(self, level: str, message: str) -> None:
        self._events.append({"level": level, "message": message, "ts": time.time()})

    # ------------------------------------------------------------------ #

    def state(self) -> dict:
        base = copy.deepcopy(self.robot_state) if (self.upstream and self.robot_state) else _stub_robot_state()
        local = self.exo.snapshot()
        robot_exo = base.get("exo") or {}
        exo = {**robot_exo,
               "usb": local["usb"], "rx_hz": local["rx_hz"], "streaming": local["streaming"],
               "frame": local["frame"], "switch_gate_open": local["switch_gate_open"],
               "source": "operator"}
        link = {**(self.link.snapshot() if self.link else {}),
                "robot_connected": self.upstream, "robot_host": self.robot_host,
                "robot_error": self.upstream_error,
                "robot_side": base.get("remote")}
        return {**base, "role": "operator", "exo": exo, "link": link}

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

    def hello(self) -> dict:
        cfg = self.robot_config if self.robot_config else self.cfg.get()
        return {"t": "hello", "config": cfg, "log": self.robot_log[-400:], **self.state()}

    async def tick(self) -> None:
        while True:
            await asyncio.sleep(1 / 30)
            try:
                if self._events:
                    events, self._events = self._events, []
                    for e in events:
                        await self.broadcast({"t": "event", **e})
                await self.broadcast({"t": "state", **self.state()})
            except Exception:
                log.exception("operator tick")

    async def follow_robot(self) -> None:
        """Keep a live state connection to the robot console; reconnect forever."""
        backoff = 1.0
        while True:
            try:
                async with ws_connect(f"{self.ws_base}/ws", additional_headers=self.headers, open_timeout=4,
                                      ping_interval=5, ping_timeout=5, max_size=None) as ws:
                    async for raw in ws:
                        m = json.loads(raw)
                        t = m.pop("t", None)
                        if t == "hello":
                            self.robot_config = m.pop("config", None)
                            self.robot_log = m.pop("log", []) or []
                            self.robot_state = m
                            if not self.upstream:
                                self.upstream, self.upstream_error, backoff = True, "", 1.0
                                self.notify("success", f"Connected to the robot PC ({self.robot_host}).")
                                await self.broadcast(self.hello())
                        elif t == "state":
                            self.robot_state = m
                        elif t == "log":
                            self.robot_log = (self.robot_log + m.get("lines", []))[-3000:]
                            await self.broadcast({"t": "log", **m})
                        elif t == "event":
                            await self.broadcast({"t": "event", **m})
            except Exception as e:
                msg = str(e)
                if "4401" in msg or "401" in msg:
                    msg = "the pairing code was refused — check --token"
                self.upstream_error = msg[:200]
            if self.upstream:
                self.notify("error", f"Lost the robot PC ({self.robot_host}). The robot holds and stops on its own.")
            self.upstream = False
            await asyncio.sleep(backoff)
            backoff = min(backoff * 1.6, 5.0)


OP: Operator | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    assert OP is not None
    loop = asyncio.get_running_loop()
    OP.exo.attach(loop)
    OP.http = httpx.AsyncClient(base_url=OP.base, headers=OP.headers, timeout=httpx.Timeout(8.0, connect=4.0))
    udp, OP.link = await start_operator_link(OP.robot_host, UDP_PORT, key_from_token(OP.token))
    OP.exo.frame_sink = OP.link.push
    exo_note = ""
    try:
        port = OP.exo.connect_usb()
        for _ in range(20):
            if OP.exo.usb_status in ("connected", "error"):
                break
            await asyncio.sleep(0.05)
        exo_note = f"connected on {port}" if OP.exo.usb_status == "connected" else OP.exo.usb_error
    except Exception as e:
        exo_note = f"not connected — {e}"
    tasks = [asyncio.create_task(OP.tick()), asyncio.create_task(OP.follow_robot()),
             asyncio.create_task(OP.link.run())]
    print("\n".join([
        "", f"  \033[1mOArm Teleop {__version__}\033[0m — operator PC", "",
        f"    Open   \033[1;36mhttp://127.0.0.1:{APP_PORT}\033[0m", "",
        f"    Robot PC     {OP.robot_host}:{OP.robot_port} (state, cameras) · UDP {UDP_PORT} (exoskeleton)",
        f"    Exoskeleton  {exo_note}",
        "", "  Ctrl+C to stop. If this PC or the link drops, the robot holds and stops on its own.", "",
    ]), flush=True)
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()
        OP.exo.disconnect_usb()
        udp.close()
        await OP.http.aclose()


APP_PORT = 8100
app = FastAPI(title="OArm Teleop (operator)", version=__version__, lifespan=lifespan)


@app.middleware("http")
async def revalidate_code(request, call_next):
    resp = await call_next(request)
    if request.url.path == "/" or request.url.path.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


# ------------------------------ local: exoskeleton ------------------------------

@app.get("/api/exo/ports")
def exo_ports() -> list[dict]:
    return list_ports()


class PortReq(BaseModel):
    port: str | None = None


@app.post("/api/exo/connect")
def exo_connect(r: PortReq) -> dict:
    try:
        if r.port:
            OP.cfg.update({"exo": {"port": r.port}})
        return {"port": OP.exo.connect_usb(r.port)}
    except Exception as e:
        return JSONResponse({"detail": str(e)}, status_code=400)


@app.post("/api/exo/disconnect")
def exo_disconnect() -> dict:
    OP.exo.disconnect_usb()
    return {"ok": True}


@app.get("/api/state")
def get_state() -> dict:
    return OP.state()


# ------------------------------ everything else: the robot ------------------------------

@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def proxy(path: str, request: Request) -> Response:
    if not OP.upstream and request.method != "GET":
        return JSONResponse({"detail": f"The robot PC ({OP.robot_host}) is not reachable."}, status_code=503)
    try:
        r = await OP.http.request(request.method, f"/api/{path}", params=request.query_params,
                                  content=await request.body(),
                                  headers={"content-type": request.headers.get("content-type", "application/json")})
    except httpx.HTTPError as e:
        return JSONResponse({"detail": f"Robot PC not reachable: {type(e).__name__}"}, status_code=503)
    return Response(r.content, status_code=r.status_code, media_type=r.headers.get("content-type"))


@app.websocket("/ws/camera/{cid}")
async def camera_ws(ws: WebSocket, cid: str) -> None:
    await ws.accept()

    query = f"?{ws.url.query}" if ws.url.query else ""    # e.g. codec=h264

    try:
        up = await ws_connect(f"{OP.ws_base}/ws/camera/{cid}{query}", additional_headers=OP.headers,
                              open_timeout=4, max_size=None, max_queue=8)
    except Exception:
        await ws.close()
        return

    async def down() -> None:            # robot -> browser
        async for msg in up:
            if isinstance(msg, str):
                await ws.send_text(msg)
            else:
                await ws.send_bytes(msg)

    async def upward() -> None:          # browser -> robot (keyframe requests); ends on close
        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if msg.get("text"):
                await up.send(msg["text"])

    tasks = [asyncio.ensure_future(down()), asyncio.ensure_future(upward())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        try:
            await up.close()
        except Exception:
            pass
        try:
            await ws.close()
        except Exception:
            pass


@app.websocket("/ws")
async def ui_ws(ws: WebSocket) -> None:
    await ws.accept()
    OP.clients.add(ws)
    try:
        await ws.send_text(json.dumps(OP.hello()))
        while True:
            await ws.receive_text()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        OP.clients.discard(ws)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/", StaticFiles(directory=WEB_DIR), name="web")


def configure(robot: str, token: str, port: int) -> FastAPI:
    global OP, APP_PORT
    OP = Operator(robot, token)
    APP_PORT = port
    return app

"""python -m oarm_teleop [--host 127.0.0.1] [--port 8100]"""

from __future__ import annotations

import argparse
import logging

import uvicorn


def main() -> None:
    ap = argparse.ArgumentParser(prog="oarm_teleop", description="OArm Teleop web console")
    ap.add_argument("--host", default="127.0.0.1",
                    help="Bind address. Use 0.0.0.0 to reach the console (and the HMI ingress) from the LAN.")
    ap.add_argument("--port", type=int, default=8100)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    from .server import H, app

    H.ui_host, H.ui_port = args.host, args.port
    if args.host not in ("127.0.0.1", "localhost"):
        logging.getLogger("oarm_teleop").warning(
            "Listening on %s — anyone on this network can control the robot from this console.", args.host)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", ws_ping_interval=20)


if __name__ == "__main__":
    main()

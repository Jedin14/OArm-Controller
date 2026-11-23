"""OArm Teleop console.

  ./run.sh                                  everything on this PC (exoskeleton, robot, cameras)
  ./run.sh --host 0.0.0.0                   same, also reachable from the LAN (pairing code required)
  ./run.sh --remote                         ROBOT PC: the exoskeleton is on another PC; listens on the
                                            tunnel (Tailscale / WireGuard) for it
  ./run.sh --operator ROBOT --token CODE    OPERATOR PC: exoskeleton here, robot at ROBOT

The pairing code can also come from the OARM_TELEOP_TOKEN environment variable
(tools/install_service.sh uses that, so the code never shows up in `ps`).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

import uvicorn


def main() -> None:
    ap = argparse.ArgumentParser(prog="oarm_teleop", description="OArm Teleop web console",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("--host", default=None,
                    help="Bind address (default 127.0.0.1; with --remote: this PC's tunnel address).")
    ap.add_argument("--port", type=int, default=8100)
    role = ap.add_mutually_exclusive_group()
    role.add_argument("--remote", action="store_true",
                      help="Robot PC with the exoskeleton on another PC (over a VPN tunnel).")
    role.add_argument("--operator", metavar="ROBOT_HOST[:PORT]",
                      help="Operator PC: the exoskeleton is here, the robot console runs at ROBOT_HOST.")
    ap.add_argument("--token", default=os.environ.get("OARM_TELEOP_TOKEN") or None,
                    help="Pairing code of the robot PC (shown in its terminal). Needed with --operator. "
                         "Default: $OARM_TELEOP_TOKEN.")
    ap.add_argument("--require-tunnel", action="store_true",
                    help="With --remote: exit (instead of listening on all interfaces) when no Tailscale/WireGuard "
                         "address exists yet. For services, which then retry until the tunnel is up.")
    ap.add_argument("--udp-port", type=int, default=None, help="UDP port for exoskeleton frames (default 8101).")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("oarm_teleop")

    if args.operator:
        if not args.token:
            ap.error("--operator needs --token (the pairing code printed by the robot PC)")
        from . import remote
        from .operator import configure
        if args.udp_port:
            remote.UDP_PORT = args.udp_port
            import oarm_teleop.operator as op_mod
            op_mod.UDP_PORT = args.udp_port
        app = configure(args.operator, args.token, args.port)
        # The operator page only serves this PC's browser.
        uvicorn.run(app, host=args.host or "127.0.0.1", port=args.port, log_level="warning", ws_ping_interval=20,
                    timeout_graceful_shutdown=3)
        return

    from .server import H, app

    host = args.host
    if args.remote:
        from .remote import tunnel_ip
        H.role = "robot"
        if not host:
            host = tunnel_ip()
            if not host and args.require_tunnel:
                log.error("No Tailscale/WireGuard address yet — exiting so the service retries.")
                return 3
            if not host:
                log.warning("No Tailscale/WireGuard address found — listening on all interfaces. "
                            "Do not expose this to the internet without a tunnel.")
                host = "0.0.0.0"
        if args.udp_port:
            H.udp_port = args.udp_port
    host = host or "127.0.0.1"
    H.ui_host, H.ui_port = host, args.port
    if host not in ("127.0.0.1", "localhost"):
        log.warning("Listening on %s — other machines need the pairing code: %s", host, H.token)
    # Open browser tabs must not keep Ctrl+C waiting: give connections 3 s, then exit.
    uvicorn.run(app, host=host, port=args.port, log_level="warning", ws_ping_interval=20,
                timeout_graceful_shutdown=3)


if __name__ == "__main__":
    sys.exit(main())

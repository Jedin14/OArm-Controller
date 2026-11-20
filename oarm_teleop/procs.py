"""Process, port and device helpers (Linux /proc based)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import psutil


def find_processes(patterns: list[str], exclude: list[str] | None = None) -> list[dict]:
    """Processes whose program matches a pattern (and whose command line has none of `exclude`).

    Only the program itself is matched — argv[0], plus argv[1] when argv[0] is an
    interpreter (python3 script.py). A shell, editor or `tail -f` that merely
    mentions a name in its arguments must never count as that program, because
    callers may terminate what this returns.
    """
    me = os.getpid()
    out = []
    for p in psutil.process_iter(["pid", "cmdline", "create_time", "name"]):
        try:
            if p.info["pid"] == me:
                continue
            argv = p.info["cmdline"] or []
            if not argv:
                continue
            prog = argv[0]
            if os.path.basename(prog).startswith(("python", "bash", "sh")) and len(argv) > 1:
                prog = f"{prog} {argv[1]}"
            if not any(pat in prog for pat in patterns):
                continue
            cmd = " ".join(argv)
            if exclude and any(x in cmd for x in exclude):
                continue
            out.append({"pid": p.info["pid"], "cmd": cmd, "started": p.info["create_time"], "name": p.info["name"]})
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return out


def tcp_listening_ports() -> set[int]:
    """All TCP ports in LISTEN state (IPv4 + IPv6), readable without root."""
    ports: set[int] = set()
    for f in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(f) as fh:
                next(fh)
                for line in fh:
                    parts = line.split()
                    if len(parts) > 3 and parts[3] == "0A":
                        ports.add(int(parts[1].rsplit(":", 1)[1], 16))
        except OSError:
            continue
    return ports


def device_holders(dev: str) -> list[dict]:
    """Processes (that we can inspect) holding `dev` open."""
    try:
        target = os.path.realpath(dev)
    except OSError:
        return []
    holders = []
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        fd_dir = f"/proc/{pid}/fd"
        try:
            for fd in os.listdir(fd_dir):
                try:
                    if os.readlink(f"{fd_dir}/{fd}") == target:
                        name = Path(f"/proc/{pid}/comm").read_text().strip()
                        holders.append({"pid": int(pid), "name": name})
                        break
                except OSError:
                    continue
        except OSError:
            continue
    return holders


def can_interfaces() -> list[dict]:
    """SocketCAN interfaces with state and bitrates (from `ip -j -d link`)."""
    try:
        res = subprocess.run(["ip", "-j", "-d", "link", "show", "type", "can"],
                             capture_output=True, text=True, timeout=2)
        items = json.loads(res.stdout or "[]")
    except Exception:
        items = []
    try:
        res = subprocess.run(["ip", "-j", "-d", "link", "show", "type", "vcan"],
                             capture_output=True, text=True, timeout=2)
        items += json.loads(res.stdout or "[]")
    except Exception:
        pass
    out = []
    seen = set()
    for it in items:
        name = it.get("ifname")
        if not name or name in seen:   # `ip -j link show type X` emits {} for non-matching links
            continue
        seen.add(name)
        info = (it.get("linkinfo") or {}).get("info_data") or {}
        out.append({
            "name": name,
            "up": "UP" in (it.get("flags") or []),
            "kind": (it.get("linkinfo") or {}).get("info_kind", "can"),
            "fd": "FD" in (info.get("ctrlmode") or []),
            "state": info.get("state"),
            "bitrate": (info.get("bittiming") or {}).get("bitrate"),
            "dbitrate": (info.get("data_bittiming") or {}).get("bitrate"),
        })
    return sorted(out, key=lambda x: x["name"] or "")


def lan_ip() -> str:
    try:
        res = subprocess.run(["hostname", "-I"], capture_output=True, text=True, timeout=1)
        ips = res.stdout.split()
        return ips[0] if ips else "127.0.0.1"
    except Exception:
        return "127.0.0.1"

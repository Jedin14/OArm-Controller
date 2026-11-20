"""Vacuum pump on the left arm: the ESP32 relay over USB serial.

Two ways to reach the pump, picked automatically:
  * ROS: when something listens on /beast_arm/vacuum (OArm-Cumotion's
    app/vacuum_bridge.py, which then owns the serial port), publish there -- the
    same latched std_msgs/Bool the pick stack uses;
  * serial: otherwise drive the ESP32 directly, with the same protocol and
    behaviour as app/vacuum_bridge.py:
  * b'1' = on, b'0' = off, 115200 baud, port opened exclusively;
  * wait 2 s after opening (many ESP32s reboot when the port opens);
  * the wanted state is written again every second, so a relay that browns
    out or a USB reset is switched back within a second;
  * unplugged: keep retrying, write the state again once it is back;
  * stopping leaves the relay as it is, so a held box is not let go.
"""

from __future__ import annotations

import glob
import logging
import os
import threading
import time
from typing import Callable

import serial

log = logging.getLogger("oarm_teleop.vacuum")

# The vacuum's ESP32 on the beast rig: its native USB (303a:1001).
ESP32_DEFAULT = "/dev/serial/by-id/usb-Espressif_USB_JTAG_serial_debug_unit_34:CD:B0:16:1D:30-if00"
BAUD = 115200
BOOT_WAIT = 2.0
RESEND = 1.0
RETRY = 1.0


def auto_port() -> str | None:
    if os.path.exists(ESP32_DEFAULT):
        return ESP32_DEFAULT
    espressif = sorted(glob.glob("/dev/serial/by-id/*Espressif*"))
    return espressif[0] if len(espressif) == 1 else None


class VacuumLink:
    def __init__(self, notify: Callable[[str, str], None], ros=None):
        self.notify = notify
        self.ros = ros                       # RosLink, for the /beast_arm/vacuum route
        self.transport = ""                  # "ros" | "serial" | ""
        self.port_setting = "auto"
        self.port = ""
        self.want: bool | None = None       # None until something asks
        self.connected = False
        self.error = ""
        self.esp32_says = ""
        self.changed_at = 0.0
        self._lock = threading.Lock()
        self._kick = threading.Event()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------ #

    def start(self, port: str = "auto") -> None:
        self.stop()
        self.port_setting = port or "auto"
        self._halt = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True, name="vacuum")
        self._thread.start()

    def stop(self) -> None:
        self._halt.set()
        self._kick.set()
        t, self._thread = self._thread, None
        if t:
            t.join(timeout=3)
        self.connected = False

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def set(self, on: bool, why: str = "") -> None:
        with self._lock:
            if self.want == on:
                return
            self.want = on
            self.changed_at = time.time()
        log.info("vacuum -> %s%s", "ON" if on else "OFF", f" ({why})" if why else "")
        self._kick.set()

    # ------------------------------------------------------------------ #

    def _resolve(self) -> str | None:
        if self.port_setting == "auto":
            p = auto_port()
            if not p:
                self.error = "No vacuum ESP32 found (USB 303a:1001). Plug it in or pick its port."
            return p
        if not os.path.exists(self.port_setting):
            self.error = f"{self.port_setting} is not there — is the ESP32 plugged in?"
            return None
        return self.port_setting

    def _run(self) -> None:
        ser = None
        sent_at = 0.0
        sent_state: bool | None = None
        rx = b""
        last_problem = ""
        ros_sent_at = 0.0
        ros_sent: bool | None = None
        while not self._halt.is_set():
            # A vacuum_bridge on /beast_arm/vacuum owns the ESP32: go through it.
            if self.ros is not None and self.ros.vacuum_listeners() > 0:
                if ser is not None:              # let the bridge have the port
                    try:
                        ser.close()
                    except Exception:
                        pass
                    ser = None
                if self.transport != "ros":
                    self.transport, ros_sent = "ros", None
                    log.info("vacuum via /beast_arm/vacuum (vacuum_bridge is running)")
                self.connected, self.error, self.port = True, "", "/beast_arm/vacuum"
                want = self.want
                if want is not None and (want != ros_sent or time.monotonic() - ros_sent_at >= RESEND):
                    try:
                        self.ros.publish_vacuum(want)
                        ros_sent, ros_sent_at = want, time.monotonic()
                    except Exception as e:
                        self.error = f"publish failed: {e}"
                self._kick.wait(0.05)
                self._kick.clear()
                continue
            if self.transport == "ros":
                self.transport, self.connected = "", False
            if ser is None:
                port = self._resolve()
                if port:
                    try:
                        ser = serial.Serial(port, BAUD, timeout=0, write_timeout=1, exclusive=True)
                        self.port = port
                        if self._halt.wait(BOOT_WAIT):
                            break
                        try:
                            ser.reset_input_buffer()
                        except (serial.SerialException, OSError):
                            pass
                        self.connected, self.error, rx = True, "", b""
                        self.transport = "serial"
                        sent_state = None
                        last_problem = ""
                        log.info("vacuum ESP32 connected: %s", port)
                    except (serial.SerialException, OSError, ValueError) as e:
                        ser = None
                        msg = str(e)
                        if "busy" in msg.lower() or "lock" in msg.lower() or "Errno 16" in msg:
                            msg = f"{port} is busy — another program (e.g. the pick stack's vacuum_bridge) has it open."
                        self.error = msg
                if ser is None:
                    self.connected = False
                    if self.error and self.error != last_problem:
                        last_problem = self.error
                        self.notify("warn", f"Vacuum: {self.error}")
                    self._kick.wait(RETRY)
                    self._kick.clear()
                    continue
            # Connected: read what the ESP32 says, write the wanted state.
            try:
                n = ser.in_waiting
                if n:
                    rx += ser.read(n)
                    *lines, rx = rx.split(b"\n")
                    rx = rx[-1024:]
                    for line in lines:
                        text = line.decode(errors="replace").strip()
                        if text:
                            self.esp32_says = text
                want = self.want
                if want is not None and (want != sent_state or time.monotonic() - sent_at >= RESEND):
                    ser.write(b"1" if want else b"0")
                    ser.flush()
                    sent_at, sent_state = time.monotonic(), want
            except (serial.SerialException, OSError) as e:
                self.error = f"serial port lost ({e}); reopening"
                self.connected = False
                try:
                    ser.close()
                except Exception:
                    pass
                ser = None
                continue
            self._kick.wait(0.05)
            self._kick.clear()
        if ser is not None:
            try:
                ser.close()           # the relay keeps its state
            except Exception:
                pass
        self.connected = False

    def snapshot(self) -> dict:
        return {
            "running": self.running,
            "connected": self.connected,
            "transport": self.transport,
            "port": self.port,
            "port_setting": self.port_setting,
            "on": bool(self.want),
            "known": self.want is not None,
            "error": self.error if not self.connected else "",
            "esp32": self.esp32_says,
        }

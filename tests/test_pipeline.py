"""Robot-stack ownership: adopt our own leftover stack, flag other workspaces, stop cleanly."""

import os
import subprocess
import time

import pytest

from oarm_teleop import pipeline as pl


class Cfg:
    def get(self, *k, default=None):
        return 1 if k == ("launch", "ws_port") else default


def spawn(argv0: str, seconds: int = 60) -> subprocess.Popen:
    """A sleeping process whose command line reads `argv0`, in its own session (like an orphan)."""
    return subprocess.Popen(["bash", "-c", f'exec -a "{argv0}" sleep {seconds}'], start_new_session=True)


@pytest.fixture
def scratch(tmp_path, monkeypatch):
    robot = tmp_path / "robot"
    (robot / "run").mkdir(parents=True)
    monkeypatch.setattr(pl, "ROBOT_DIR", robot)
    monkeypatch.setattr(pl, "RUN_DIR", robot / "run")
    monkeypatch.setattr(pl, "STACK_LOG", robot / "run" / "stack.log")
    monkeypatch.setattr(pl, "LAUNCH_FILE", str(robot / "teleop.launch.py"))
    procs = []
    yield robot, procs
    for p in procs:
        try:
            os.killpg(p.pid, 9)
        except ProcessLookupError:
            pass


def test_adopts_leftover_stack_and_stops_it(scratch):
    robot, procs = scratch
    launch = spawn(f"python3 /opt/ros/humble/bin/ros2 launch {robot}/teleop.launch.py mode:=sim")
    procs.append(launch)
    time.sleep(0.3)
    p = pl.Pipeline(Cfg(), None)
    p.refresh()
    snap = p.snapshot()
    assert snap["running"] and snap["adopted"] and snap["mode"] == "sim"
    with pytest.raises(RuntimeError, match="already running"):
        p.start({"mode": "sim"})
    p.stop(timeout=3)
    assert launch.wait(timeout=5) is not None          # the whole group got Ctrl+C
    assert not p.snapshot()["running"]


def test_other_workspace_is_foreign_and_blocks_start(scratch):
    robot, procs = scratch
    other = spawn("/opt/ros/humble/lib/controller_manager/ros2_control_node --params-file "
                  "/home/someone/workspaces/pick_ws/install/x.yaml")
    ours = spawn(f"/usr/bin/python3 {robot}/nodes/bin/websocket_teleoperator --ros-args")
    procs += [other, ours]
    time.sleep(0.3)
    p = pl.Pipeline(Cfg(), None)
    p.refresh()
    snap = p.snapshot()
    assert snap["components"]["websocket"]["up"] is True                  # ours
    mine = [f for f in snap["foreign"] if f["pid"] == other.pid]
    assert mine and mine[0]["where"] == "pick_ws"                          # someone else's
    assert not snap["running"]
    with pytest.raises(RuntimeError, match="Another robot stack"):
        p.start({"mode": "sim", "right_can": "can0", "left_can": "can1", "can_bitrate": 1,
                 "can_data_bitrate": 1, "gripper_scale": 0.05, "ws_port": 19191})
    # never touched: the foreign process is still there
    assert other.poll() is None

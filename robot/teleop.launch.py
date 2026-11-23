"""OArm Teleop robot stack — only what teleoperation needs.

    exoskeleton data (from the web console, ws://127.0.0.1:<ws_port>)
        → websocket_teleoperator   /exo/joint_command   (switch gate, trigger mapping)
        → exo_retargeting_node     /<side>_arm/joint_command
        → exoskeleton_bridge_node  smoothing, slew limits, homing, gripper torque cap
        → ros2_control (OpenArm v10 bimanual, CAN or fake hardware)

No RViz: the web console draws the robot. Started by start.sh, which sources
the colcon build in ./install and checks the CAN interfaces first.
"""

import os
import sys

import xacro
from ament_index_python.packages import get_package_share_directory
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument, ExecuteProcess, OpaqueFunction, RegisterEventHandler, TimerAction
from launch.event_handlers import OnProcessExit
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node

HERE = os.path.dirname(os.path.abspath(__file__))
NODES = os.path.join(HERE, "nodes")
PARAMS = os.path.join(HERE, "config", "teleop_params.yaml")
CONTROLLERS = os.path.join(HERE, "config", "openarm_v10_bimanual_controllers.yaml")

ARGS = {
    "mode": ("sim", "sim = fake hardware, real = OpenArm motors over CAN"),
    "right_can": ("can0", "CAN interface of the right arm"),
    "left_can": ("can1", "CAN interface of the left arm"),
    "can_fd": ("true", "CAN-FD (true) or classic CAN (false)"),
    "ws_port": ("19191", "port the teleop node listens on for exoskeleton data"),
    "gripper_scale": ("0.05", "exoskeleton trigger (0..1) to gripper metres"),
    "joint_speed": ("1.8", "bridge slew limit per joint, rad/s"),
    "left_multipliers": ("[1.0,1.0,1.0,1.0,1.0,1.0,1.0]", "per-joint sign/scale, left arm"),
    "right_multipliers": ("[1.0,1.0,1.0,1.0,1.0,1.0,1.0]", "per-joint sign/scale, right arm"),
    "left_gripper_reverse": ("false", "reverse the left gripper input"),
    "right_gripper_reverse": ("false", "reverse the right gripper input"),
}


def py_node(name: str, overrides: dict) -> ExecuteProcess:
    """Run one exoskeleton node straight from ./nodes with the shared params file."""
    cmd = [sys.executable, os.path.join(NODES, "bin", name), "--ros-args", "--params-file", PARAMS]
    for k, v in overrides.items():
        cmd += ["-p", f"{k}:={v}"]
    env = {
        "PYTHONPATH": NODES + os.pathsep + os.environ.get("PYTHONPATH", ""),
        "OARM7DOF_REPO_ROOT": NODES,     # where the bridge finds oarm7dof_direct_io.py
        "PYTHONUNBUFFERED": "1",
    }
    return ExecuteProcess(name=name, cmd=cmd, output="screen", additional_env=env)


def setup(context):
    a = {k: LaunchConfiguration(k).perform(context) for k in ARGS}
    fake = "false" if a["mode"] == "real" else "true"

    description = xacro.process_file(
        os.path.join(get_package_share_directory("openarm_description"), "urdf", "robot", "v10.urdf.xacro"),
        mappings={
            "arm_type": "v10",
            "bimanual": "true",
            "use_fake_hardware": fake,
            "ros2_control": "true",
            "can_fd": a["can_fd"],
            "right_can_interface": a["right_can"],
            "left_can_interface": a["left_can"],
        },
    ).toprettyxml(indent="  ")
    robot_description = {"robot_description": description}

    robot_state_publisher = Node(package="robot_state_publisher", executable="robot_state_publisher",
                                 output="screen", parameters=[robot_description])
    control = Node(package="controller_manager", executable="ros2_control_node", output="both",
                   parameters=[robot_description, CONTROLLERS])
    joint_states = Node(package="controller_manager", executable="spawner",
                        arguments=["joint_state_broadcaster", "--controller-manager", "/controller_manager"])
    # Forward position controllers command 7 arm joints + the finger joint per side.
    arm_controllers = Node(package="controller_manager", executable="spawner",
                           arguments=["left_forward_position_controller", "right_forward_position_controller",
                                      "-c", "/controller_manager"])

    teleop = py_node("websocket_teleoperator", {"websocket_port": a["ws_port"]})
    retarget = py_node("exo_retargeting_node", {})
    bridge = py_node("exoskeleton_bridge_node", {
        "gripper_scaling_factor": a["gripper_scale"],
        "joint_max_delta_per_sec": a["joint_speed"],
        "left_joint_multipliers": a["left_multipliers"],
        "right_joint_multipliers": a["right_multipliers"],
        "left_gripper_reverse": a["left_gripper_reverse"],
        "right_gripper_reverse": a["right_gripper_reverse"],
        "right_can_interface": a["right_can"],
        "left_can_interface": a["left_can"],
    })

    return [
        robot_state_publisher,
        control,
        teleop,
        retarget,
        TimerAction(period=1.0, actions=[joint_states, arm_controllers]),
        # The bridge seeds itself from /joint_states and drives the controllers,
        # so it only starts once the controller spawner has finished.
        RegisterEventHandler(OnProcessExit(target_action=arm_controllers, on_exit=[bridge])),
    ]


def generate_launch_description():
    return LaunchDescription(
        [DeclareLaunchArgument(k, default_value=v, description=d) for k, (v, d) in ARGS.items()]
        + [OpaqueFunction(function=setup)]
    )

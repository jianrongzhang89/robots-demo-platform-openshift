"""Run one forced action with Gazebo wheel controllers and simulator-clock cameras."""
from collections import deque
import csv
import math
import os
import signal
import subprocess
import threading
import time

import numpy as np
from PIL import Image as PillowImage
from gz.transport13 import Node
from gz.msgs10.camera_info_pb2 import CameraInfo
from gz.msgs10.double_pb2 import Double
from gz.msgs10.image_pb2 import Image, PixelFormatType
from gz.msgs10.pose_v_pb2 import Pose_V

from mission_scene import bay_path, cart_y, release_times, speed_limit, write_json


def stamp(msg):
    return msg.header.stamp.sec + msg.header.stamp.nsec * 1e-9


class Recorder:
    def __init__(self, node, directory):
        self.directory = directory
        self.lock = threading.Lock()
        self.poses = []
        self.images = {name: deque(maxlen=24) for name in ("fixed", "rgb", "depth")}
        self.calibrations = {}
        self.captures = {}
        node.subscribe(Pose_V, "/world/warehouse/pose/info", self.receive_pose)
        for name, topic in (("fixed", "/warehouse/fixed/image"), ("rgb", "/robot_1/camera/image"),
                            ("depth", "/robot_1/camera/depth_image")):
            node.subscribe(Image, topic, lambda msg, key=name: self.receive_image(key, msg))
        for name, topic in (("fixed", "/warehouse/fixed"), ("onboard", "/robot_1/camera")):
            node.subscribe(CameraInfo, topic + "/camera_info", lambda msg, key=name: self.receive_info(key, msg))

    def receive_pose(self, msg):
        p = next((p for p in msg.pose if p.name == "robot_1"), None)
        if p is None:
            return
        q = p.orientation
        t = stamp(msg)
        with self.lock:
            if self.poses and t <= self.poses[-1]["t"]:
                return
            self.poses.append(dict(t=t, x=p.position.x, y=p.position.y, z=p.position.z,
                                   quaternion=[q.x, q.y, q.z, q.w],
                                   yaw=math.atan2(2*(q.w*q.z + q.x*q.y), 1-2*(q.y*q.y + q.z*q.z))))

    def receive_image(self, key, msg):
        with self.lock:
            self.images[key].append((stamp(msg), msg))

    def receive_info(self, key, msg):
        with self.lock:
            self.calibrations.setdefault(key, dict(t=stamp(msg), width=msg.width, height=msg.height,
                                                   K=list(msg.intrinsics.k), P=list(msg.projection.p)))

    def capture(self, decision, cutoff, keys):
        files = []
        with self.lock:
            selected = {k: [(t, m) for t, m in self.images[k] if cutoff-1.5 <= t <= cutoff] for k in keys}
        if "depth" in selected:
            # RGB and depth callbacks can straddle the capture callback for the same exposure.
            paired = {t for t, _ in selected["rgb"]} & {t for t, _ in selected["depth"]}
            selected = {k: [(t, m) for t, m in frames if t in paired] for k, frames in selected.items()}
        for key, frames in selected.items():
            if len(frames) < 3 or cutoff - frames[-1][0] > .65:
                raise RuntimeError(f"{decision}: missing or stale {key} frames at {cutoff:.3f}")
            for t, msg in frames:
                fmt = PixelFormatType.Name(msg.pixel_format_type)
                ext = "npy" if key == "depth" else "png"
                path = self.directory / f"{decision}-{key}-{round(t*1e9)}.{ext}"
                if fmt == "R_FLOAT32" and key == "depth":
                    depth = np.frombuffer(msg.data, dtype="<f4").reshape(msg.height, msg.step//4)
                    np.save(path, depth[:, :msg.width], allow_pickle=False)
                elif fmt == "RGB_INT8" and key != "depth":
                    PillowImage.frombytes("RGB", (msg.width, msg.height), msg.data,
                                          "raw", "RGB", msg.step).save(path)
                else:
                    raise RuntimeError(f"Unexpected {key} pixel format {fmt}")
                files.append(dict(stream=key, t=t, file=path.name))
        self.captures[decision] = dict(cutoff_s=cutoff, frames=files)


def follow(node, recorder, cfg, case, seed, gz, events, *, choose=None):
    _, route, side, _, slow = case
    path = cfg["routes"][route][1:] + bay_path(side)
    wheels = [node.advertise(f"/warehouse/{s}/cmd_vel", Double) for s in ("left", "right")]
    index = 0
    last = -1.
    released = set()
    holding = None
    stop_at = None
    arrived = None
    releases = release_times(cfg, seed)
    last_motion = None
    wall_start = time.monotonic()
    try:
        while time.monotonic()-wall_start < 480:
            time.sleep(.003)
            if gz.poll() is not None:
                raise RuntimeError(f"Gazebo exited with {gz.returncode}")
            with recorder.lock:
                p = recorder.poses[-1] if recorder.poses else None
            if p is None or p["t"] <= last:
                continue
            t, x, y, yaw = p["t"], p["x"], p["y"], p["yaw"]
            last = t
            cart_positions = [cart_y(t-cfg["dispatch_s"], release, cfg["cart_park_y_m"], case.traffic)
                             for release in releases]
            v = w = 0.
            if t >= cfg["dispatch_s"] and "dispatch" not in recorder.captures:
                if t-cfg["dispatch_s"] > .5:
                    raise RuntimeError("Missed the matched dispatch clock")
                recorder.capture("dispatch", cfg["dispatch_s"], ["fixed"])
                if choose and route != "bay_reset":
                    route = choose("aisle", recorder, cfg["dispatch_s"], cfg)
                    path = cfg["routes"][route][1:] + bay_path(side)
                events.append(dict(event="dispatch", t=cfg["dispatch_s"]))
            if arrived is not None:
                if t-arrived >= .6:
                    return
            elif "dispatch" in recorder.captures:
                target = path[index]
                tx, ty = cfg["nodes"][target]
                distance = math.hypot(tx-x, ty-y)
                if route == "direct" and holding is None:
                    for i, crossing in enumerate(cfg["crossings_x_m"]):
                        if i not in released and x >= crossing-cfg["stop_line_offset_m"]:
                            if abs(cart_positions[i]) < .65:
                                holding = i
                                events.append(dict(event="yield", t=t, crossing=i))
                                last_motion = (t, x, y)
                            else:
                                released.add(i)
                            break
                if holding is not None:
                    if math.hypot(x-last_motion[1], y-last_motion[2]) > .006:
                        last_motion = (t, x, y)
                    if stop_at is None and t-last_motion[0] >= .4:
                        stop_at = last_motion[0]
                        events.append(dict(event="stop", t=stop_at, crossing=holding))
                    if abs(cart_positions[holding]) >= .65:
                        if stop_at is None:
                            raise RuntimeError("Occupied crossing cleared before the robot settled")
                        events.append(dict(event="release", t=t, crossing=holding))
                        released.add(holding)
                        holding = stop_at = None
                elif distance < .045:
                    if target == "bay_entry":
                        recorder.capture("bay_entry", t, ["rgb", "depth"])
                        if choose and route == "bay_reset":
                            for wheel in wheels:
                                wheel.publish(Double(data=0.))
                            side = choose("bay", recorder, t, cfg)
                            path = path[:index+1] + bay_path(side)
                        events.append(dict(event="bay_entry", t=t))
                    if target == "arrival":
                        events.append(dict(event="arrival", t=t))
                        arrived = t
                    else:
                        index += 1
                else:
                    angle = math.remainder(math.atan2(ty-y, tx-x)-yaw, 2*math.pi)
                    cap = speed_limit(cfg, slow, x, y)
                    w = max(-.45, min(.45, 1.6*angle))
                    if abs(angle) < .30:
                        v = min(cap, .8*distance)
            for wheel, speed in zip(wheels, (v-w*.287/2, v+w*.287/2)):
                wheel.publish(Double(data=speed/.033))
        raise RuntimeError(f"Timed out at waypoint {index}, sim time {last:.2f}")
    finally:
        for wheel in wheels:
            wheel.publish(Double(data=0.))


def execute(directory, cfg, case, seed, *, driver=follow):
    node = Node()
    recorder = Recorder(node, directory)
    events = []
    env = dict(os.environ, WAREHOUSE_ENERGY_TRACE=str(directory/"energy.csv"),
               WAREHOUSE_TORQUE_TRACE=str(directory/"torque.csv"),
               WAREHOUSE_AUXILIARY_W=str(cfg["auxiliary_w"]), WAREHOUSE_DRIVE_EFFICIENCY=str(cfg["efficiency"]))
    with (directory / "gazebo.log").open("w") as log:
        gz = subprocess.Popen(["gz", "sim", "-s", "-r", "--headless-rendering", str(directory/"world.sdf")],
                              env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            driver(node, recorder, cfg, case, seed, gz, events)
        finally:
            if gz.poll() is None:
                os.killpg(gz.pid, signal.SIGTERM)
            try:
                gz.wait(timeout=7)
            except subprocess.TimeoutExpired:
                os.killpg(gz.pid, signal.SIGKILL)
                gz.wait()
            write_json(directory/"events.json", events)
            write_json(directory/"captures.json", recorder.captures)
            write_json(directory/"calibration.json", recorder.calibrations)
            with recorder.lock:
                with (directory/"pose.csv").open("w", newline="") as file:
                    writer = csv.writer(file)
                    writer.writerow(["t", "x", "y", "z", "yaw", "qx", "qy", "qz", "qw"])
                    for row in recorder.poses:
                        writer.writerow([row[k] for k in ("t", "x", "y", "z", "yaw")] + row["quaternion"])

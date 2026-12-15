"""Run a complete closed-loop warehouse delivery with RMF, Gazebo and the Nav2 bay planner."""
import argparse
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time

import numpy as np

from build_mission_examples import crossing_snapshot
from mission_audit import audit_trial, observations, read, table
from mission_client import Client, ENDPOINT, select_aisle
from mission_pilot import conditions
from mission_scene import FIXTURE, ROOT, SOURCE, Mission, build, speed_limit, write_json

POLICY = ROOT / "config/warehouse-energy/mission-serving-v1.json"
SCENARIOS = {
    "quiet-left": ("quiet", "left", "served"),
    "sustained-left": ("sustained", "left", "served"),
    "quiet-right": ("quiet", "right", "served"),
    "unavailable": ("sustained", "left", "unavailable"),
    "unavailable-right": ("quiet", "right", "unavailable"),
    "stale": ("sustained", "left", "stale"),
    "timeout": ("sustained", "left", "timeout"),
    "wrong-version": ("sustained", "left", "wrong-version"),
    "restored": ("sustained", "left", "served"),
    "script-direct-left": ("quiet", "left", "script-direct-left"),
    "script-bypass-right": ("quiet", "left", "script-bypass-right"),
}


def latest_row(path, cutoff):
    with path.open("rb") as f:
        headers = f.readline().decode().strip().split(",")
        f.seek(max(f.tell(), path.stat().st_size - 65536))
        lines = f.read().decode().splitlines()
    for line in reversed(lines):
        values = line.split(",")
        if len(values) == len(headers) and float(values[0]) <= cutoff and all(values):
            return {k: float(v) for k, v in zip(headers, values)}
    raise ValueError("No causal sensor row in " + path.name)


def live_observation(rec, decision, t, cfg):
    d = rec.directory
    e = latest_row(d / "energy.csv", t)
    with rec.lock:
        poses = [p for p in rec.poses if t - 2.2 <= p["t"] <= t]
        info = rec.calibrations.copy()
    arrays = {k: np.array([p[k] for p in poses]) for k in ("t", "x", "y", "z", "yaw")}
    arrays.update(
        {k: np.array([p["quaternion"][i] for p in poses]) for i, k in enumerate(("qx", "qy", "qz", "qw"))}
    )
    energy = {k: np.array([v]) for k, v in e.items()}
    write_json(d / "captures.json", rec.captures)
    write_json(d / "calibration.json", info)
    obs = observations(d, arrays, energy, {decision: t}, cfg, decisions=[decision])[decision]
    if decision == "dispatch":
        obs["telemetry"]["crossings"] = crossing_snapshot(d, cfg, t)
    return obs


class Motion:
    def __init__(self, nav, client, policy, mode):
        self.nav, self.client, self.policy, self.mode = nav, client, policy, mode
        self.decisions = {}
        self.path = []
        self.route = None

    def decide(self, rec, task, t, cfg):
        decision = "dispatch" if task == "aisle" else "bay_entry"
        candidates = (
            {"direct": {}}
            if task == "aisle"
            else {
                s: dict(candidate_waypoints_xy_m=[cfg["nodes"][s + k] for k in ("_in", "_out")])
                for s in ("left", "right")
            }
        )
        try:
            rec.capture(decision, t, ["fixed"] if task == "aisle" else ["rgb", "depth"])
            obs = live_observation(rec, decision, t, cfg)
            if self.mode == "geometric":
                row = dict(mode="local", task=task, cutoff_s=t)
            elif self.mode.startswith("script-"):
                a, b = self.mode.split("-")[1:]
                costs = (
                    {"direct": 0.0 if a == "direct" else 120.0}
                    if task == "aisle"
                    else {s: 0.0 if s == b else 45.0 for s in candidates}
                )
                row = dict(
                    mode="scripted",
                    task=task,
                    cutoff_s=t,
                    predictions={k: dict(seconds=v, upper_s=v) for k, v in costs.items()},
                )
            else:
                request = dict(obs)
                if self.mode == "stale":
                    request["frames"] = [dict(f, t=f["t"] - 3.0) for f in obs["frames"]]
                row = self.client.predict(
                    task, request, candidates, lambda n: (rec.directory / n).read_bytes(), deadline=1.0
                )
                with rec.lock:
                    row["applied_age_sim_s"] = rec.poses[-1]["t"] - t
                if row["mode"] == "served" and row["applied_age_sim_s"] > 1.5:
                    row.pop("predictions")
                    row.update(mode="fallback", reason="expired_at_robot")
        except (ValueError, RuntimeError, OSError, KeyError) as exc:
            row = dict(mode="fallback", task=task, cutoff_s=t, reason=str(exc))
            obs = None
        if task == "aisle":
            if obs is None:
                sample = latest_row(rec.directory / "energy.csv", t)
                if t - sample["sim_s"] > 0.2:
                    raise RuntimeError("Dispatch deferred because battery telemetry is stale")
                try:
                    crossings = crossing_snapshot(rec.directory, cfg, t)
                except (ValueError, OSError):
                    crossings = []
                state = dict(
                    soc_fraction=sample["soc_fraction"], payload_kg=cfg["payload_kg"], crossings=crossings
                )
            else:
                state = obs["telemetry"]
            choice = select_aisle(self.policy, state, row)
            row["selection"] = choice
            self.route = choice["selected"]
            if self.route is None:
                raise RuntimeError("Dispatch deferred by deadline or reserve")
            self.nav.dispatch(self.route)
        else:
            self.path = self.nav.plan(row.get("predictions"))
        self.decisions[task] = row
        write_json(rec.directory / "decisions.json", self.decisions)

    def drive(self, node, rec, cfg, case, seed, gz, events):
        from gz.msgs10.double_pb2 import Double

        self.nav.recorder = rec
        wheels = [node.advertise(f"/warehouse/{s}/cmd_vel", Double) for s in ("left", "right")]

        def command(v=0.0, w=0.0):
            for pub, s in zip(wheels, (v - w * 0.287 / 2, v + w * 0.287 / 2)):
                pub.publish(Double(data=s / 0.033))

        last = -1.0
        arrived = None
        passed = set()
        hold = None
        stop = None
        still = None
        bay_index = 0
        start = time.monotonic()
        try:
            while time.monotonic() - start < 450:
                time.sleep(0.003)
                if gz.poll() is not None:
                    raise RuntimeError("Gazebo exited")
                with rec.lock:
                    p = rec.poses[-1] if rec.poses else None
                if not p or p["t"] <= last:
                    continue
                last = t = p["t"]
                x, y, yaw = p["x"], p["y"], p["yaw"]
                self.nav.pose = [x, y, yaw]
                self.nav.sim_s = t
                if self.nav.role == "gazebo":
                    self.nav.check_sync()
                if self.route is None:
                    if t >= cfg["dispatch_s"]:
                        self.decide(rec, "aisle", cfg["dispatch_s"], cfg)
                        events.append(dict(event="dispatch", t=cfg["dispatch_s"]))
                    continue
                if arrived is not None:
                    command()
                    if t - arrived > 2:
                        return
                    continue
                if self.nav.response and not self.nav.response.get("success"):
                    raise RuntimeError(str(self.nav.response))
                with self.nav.lock:
                    activity = self.nav.activity
                if activity is None:
                    command()
                    continue
                dest, execution = activity
                at_bay = math.dist(dest, cfg["nodes"]["bay_entry"]) < 0.05
                final = math.dist(dest, cfg["nodes"]["arrival"]) < 0.05
                if self.route == "direct" and not self.path:
                    for i, cx in enumerate(cfg["crossings_x_m"]):
                        if i in passed or x < cx - cfg["stop_line_offset_m"]:
                            continue
                        pos = latest_row(rec.directory / f"cart-{i}.csv", t)
                        if t - pos["t"] > 0.2:
                            raise RuntimeError("Stale crossing position")
                        if abs(pos["y"]) < 0.65:
                            if hold is None:
                                hold = i
                                still = (t, x, y)
                                events.append(dict(event="yield", t=t, crossing=i))
                            if math.hypot(x - still[1], y - still[2]) > 0.006:
                                still = (t, x, y)
                            if stop is None and t - still[0] >= 0.4:
                                stop = still[0]
                                events.append(dict(event="stop", t=stop, crossing=i))
                        else:
                            if hold == i:
                                events.append(dict(event="release", t=t, crossing=i))
                                hold = stop = None
                            passed.add(i)
                        break
                if hold is not None:
                    command()
                    continue
                distance = math.dist((x, y), dest)
                if distance < 0.045:
                    command()
                    if at_bay and not self.path:
                        self.decide(rec, "bay", t, cfg)
                        events.append(dict(event="bay_entry", t=t))
                    if final:
                        arrived = t
                        events.append(dict(event="arrival", t=t))
                    self.nav.reached(execution)
                    continue
                tx, ty = dest
                if final:
                    if not self.path:
                        raise RuntimeError("RMF arrived at bay goal without decision")
                    while bay_index < len(self.path) - 1 and math.dist(self.path[bay_index], (x, y)) < 0.16:
                        bay_index += 1
                    tx, ty = self.path[bay_index]
                angle = math.remainder(math.atan2(ty - y, tx - x) - yaw, 2 * math.pi)
                v = min(speed_limit(cfg, case.slow_side, x, y), 0.8 * distance) if abs(angle) < 0.30 else 0.0
                command(v, max(-0.45, min(0.45, 1.6 * angle)))
            raise TimeoutError(
                f"RMF/motion timed out at {self.nav.pose} (sim {last}, callbacks {self.nav.callbacks_log[-3:]})"
            )
        finally:
            command()


def main(args, *, mission_spec=None, served_identity=None, served_endpoint=ENDPOINT, geometric=False):
    from mission_navigation import Navigation, configure
    import rclpy

    cfg = read(FIXTURE)
    regime, slow, mode = (
        SCENARIOS[args.scenario]
        if mission_spec is None
        else (mission_spec["traffic"]["regime"], mission_spec["slow_side"], "served")
    )
    if geometric:
        mode = "geometric"
    seed = 730031
    bay_seed = seed + 1
    if mission_spec is not None:
        seed, bay_seed = mission_spec["traffic"]["seed"], mission_spec["bay"]["seed"]
        cfg["payload_kg"] = mission_spec["bay"]["payloads_kg"][0]
    cfg.update(conditions(seed, "aisle", regime))
    cfg.update(conditions(bay_seed, "bay"))
    if mission_spec is not None:
        cfg.update(mission_spec.get("bay_overrides", {}))
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    case = Mission(args.scenario, "undecided", "undecided", "busy", slow)
    build(cfg, SOURCE, out, "undecided", slow, "busy", seed, args.rtf)
    write_json(out / "effective-fixture.json", cfg)
    if mission_spec is not None:
        write_json(out / "frozen-groups.json", mission_spec)
    role = os.environ.get("MISSION_ROLE", "local")
    if role not in ("local", "gazebo", "nav2", "rmf"):
        raise ValueError(f"Unknown mission role {role}")
    configure(out, cfg, federated=role != "local")
    rclpy.init()
    if role in ("local", "rmf"):
        import rmf_adapter

        rmf_adapter.init_rclcpp()
    if role == "gazebo":
        from mission_federation import RemoteNavigation

        nav = RemoteNavigation(out)
    else:
        nav = Navigation(out, cfg, role)
    if role in ("rmf", "nav2"):
        from mission_federation import Worker

        worker = Worker(nav)
    root = Path("/opt/ros/jazzy/lib")
    commands = {
        "schedule": [
            root / "rmf_traffic_ros2/rmf_traffic_schedule",
            "--ros-args",
            "-p",
            "use_sim_time:=true",
        ],
        "dispatcher": [
            root / "rmf_task_ros2/rmf_task_dispatcher",
            "--ros-args",
            "-p",
            "use_sim_time:=true",
            "-p",
            "bidding_time_window:=1.0",
        ],
        "planner": [
            root / "nav2_planner/planner_server",
            "--ros-args",
            "--params-file",
            out / "planner.yaml",
        ],
        "lifecycle": [
            root / "nav2_lifecycle_manager/lifecycle_manager",
            "--ros-args",
            "-p",
            "autostart:=true",
            "-p",
            "node_names:=[planner_server]",
        ],
    }
    if role == "nav2":
        commands["lifecycle"].extend(["-p", "use_sim_time:=true"])
    owned = {"gazebo": (), "rmf": ("schedule", "dispatcher"), "nav2": ("planner", "lifecycle")}
    with contextlib.ExitStack() as stack:
        children = []
        try:
            for name in owned.get(role, commands):
                cmd = commands[name]
                if role == "nav2" and name == "lifecycle":
                    worker.wait_for_transform()
                log = stack.enter_context((out / (name + ".log")).open("w"))
                children.append(
                    subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
                )
            if role in ("rmf", "nav2"):
                return worker.serve()
            nav.start_fleet()
            policy = read(POLICY)
            endpoint = served_endpoint
            identity = served_identity or policy["identity"]
            if mode == "unavailable":
                endpoint = "https://127.0.0.1:1/unavailable"
            if mode == "wrong-version":
                identity = dict(identity, version="injected-wrong-version")
            if mode == "timeout":

                class Delayed(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers["Content-Length"]))
                        time.sleep(1.5)

                    def log_message(self, *args):
                        pass

                delayed = ThreadingHTTPServer(("127.0.0.1", 0), Delayed)
                threading.Thread(target=delayed.serve_forever, daemon=True).start()
                stack.callback(delayed.server_close)
                stack.callback(delayed.shutdown)
                endpoint = f"http://127.0.0.1:{delayed.server_port}/delayed"
            client = Client(identity, endpoint=endpoint)

            from mission_trial import execute

            handler = Motion(nav, client, policy, mode)
            execute(out, cfg, case, seed, driver=handler.drive)
            nav.finish()
            middle = [p[1] for p in handler.path if 14 < p[0] < 15]
            side = "left" if np.mean(middle) > 0 else "right"
            case = case._replace(route=handler.route, side=side)
            write_json(
                out / "design.json",
                dict(
                    mission=case.name,
                    route=case.route,
                    side=side,
                    traffic=case.traffic,
                    slow_side=slow,
                    seed=seed,
                    payload_kg=cfg["payload_kg"],
                ),
            )
            result = audit_trial(out, cfg, case, seed)
            write_json(out / "outcome.json", result)
        finally:
            for child in reversed(children):
                if child.poll() is None:
                    os.killpg(child.pid, signal.SIGTERM)
            for child in children:
                try:
                    child.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("scenario", choices=SCENARIOS)
    p.add_argument("output", type=Path)
    p.add_argument("--rtf", type=float, default=3.0)
    opts = p.parse_args()
    try:
        main(opts)
    except BaseException:
        import traceback

        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)
    sys.stdout.flush()
    os._exit(0)

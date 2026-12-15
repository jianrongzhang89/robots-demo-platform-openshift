"""Warehouse federation. Only state and explicit command/result topics cross DDS domains."""
import json
import math
import queue
import threading
import time
import uuid

from mission_scene import write_json

ROLES = ("rmf", "nav2")
STATE = "/mission/state"
ARTIFACTS = {"rmf": ("dispatch.json", "task-request.json"), "nav2": ("bay-plan.json",)}


def topics(role):
    return [f"/mission/{role}/{suffix}" for suffix in ("command", "result", "status")]


class Timeline:
    """One Gazebo epoch per mission. Never rewind a local ROS clock or TF pose."""

    def __init__(self):
        self.ns = -1
        self.samples = self.dropped = 0

    def accept(self, ns, pose):
        if type(ns) is not int or ns < 0 or len(pose) != 3 or not all(map(math.isfinite, pose)):
            raise ValueError("Invalid simulator state")
        if ns <= self.ns:
            self.dropped += 1
            return False
        self.ns = ns
        self.samples += 1
        return True


class Results:
    """Serialize requests on the worker's main thread and replay lost acknowledgements."""

    def __init__(self):
        self.cache = {}

    def execute(self, message, handle):
        key = message["id"]
        if key not in self.cache:
            try:
                result = dict(value=handle(message["op"], message["arg"]))
            except Exception as exc:
                result = dict(error=f"{type(exc).__name__}: {exc}")
            self.cache[key] = dict(id=key, **result)
        return self.cache[key]


def publish(pub, data):
    from std_msgs.msg import String

    pub.publish(String(data=json.dumps(data, allow_nan=False)))


class Worker:
    def __init__(self, nav):
        from std_msgs.msg import String
        from tf2_ros import Buffer, TransformListener

        self.nav = nav
        self.timeline = Timeline()
        self.ready = False
        self.sequence = 0
        self.commands = queue.Queue()
        if nav.role == "nav2":
            self.buffer = Buffer()
            self.listener = TransformListener(self.buffer, nav)
        command, result, status = topics(nav.role)
        self.result = nav.create_publisher(String, result, 10)
        self.status = nav.create_publisher(String, status, 5)
        nav.create_subscription(String, STATE, self.receive_state, 1)
        nav.create_subscription(String, command, lambda m: self.commands.put(json.loads(m.data)), 10)
        nav.create_timer(0.05, self.report)

    def receive_state(self, msg):
        ns, pose = json.loads(msg.data)
        if self.timeline.accept(ns, pose):
            self.nav.relay_state(ns, pose)
        elif ns == self.timeline.ns == 0 and self.nav.role == "nav2":
            # Late TF listeners need the spawn pose before Gazebo starts.
            self.nav.send_transform()

    def wait_for_transform(self):
        from rclpy.time import Time
        from mission_navigation import wait

        wait(lambda: self.buffer.can_transform("map", "base_footprint", Time()), 150, "Nav2 spawn TF")

    def report(self):
        n = self.nav
        self.sequence += 1
        status = dict(seq=self.sequence, ns=self.timeline.ns, ready=self.ready)
        if n.role == "rmf":
            with n.lock:
                status["activity"] = [n.activity[0], n.goal_id] if n.activity else None
                status["rejected"] = bool(n.response and not n.response.get("success"))
        else:
            status["costmap"] = n.costmap is not None
        publish(self.status, status)

    def handle(self, op, arg):
        n = self.nav
        if op == "probe":
            return n.role
        if op == "finish":
            n.finish()
            names = ARTIFACTS[n.role]
            return dict(
                clock=vars(self.timeline).copy(),
                files={k: json.loads((n.directory / k).read_text()) for k in names},
            )
        if n.role == "rmf":
            if op == "dispatch" and n.task is None:
                n.dispatch(arg)
                return
            if op == "reached":
                with n.lock:
                    if not n.activity or arg != n.goal_id:
                        raise ValueError("Obsolete RMF goal")
                    n.reached(n.activity[1])
                return
        elif op == "plan":
            return n.plan(arg)
        raise ValueError(f"Invalid {n.role} operation {op}")

    def serve(self):
        from mission_navigation import wait

        if self.nav.role == "rmf":
            self.nav.start_fleet()
        else:
            # The costmap only publishes once simulation time advances.
            wait(self.nav.action.server_is_ready, 45, "Nav2 action server")
        self.ready = True
        print(self.nav.role, "ready", flush=True)
        results = Results()
        while True:
            message = self.commands.get(timeout=500)
            publish(self.result, results.execute(message, self.handle))


class RemoteNavigation:
    """Gazebo-side interface used by Motion. ROS callbacks continue during inference and planning."""

    role = "gazebo"

    def __init__(self, directory):
        import rclpy
        from rclpy.node import Node
        from rosgraph_msgs.msg import Clock
        from std_msgs.msg import String

        self.directory = directory
        self.node = Node("mission_runner")
        self.pose = [0.0, 0.0, 0.0]
        self.sim_s = 0
        self.activity = self.recorder = self.response = None
        self.callbacks_log = []
        self.lock = threading.RLock()
        self.completed = set()
        self.commands = {}
        self.status = {}
        self.results = {}
        self.clock_stats = {role: dict(samples=0, max_lag_s=0.0) for role in ROLES}
        for role in ROLES:
            command, result, status = topics(role)
            self.commands[role] = self.node.create_publisher(String, command, 10)
            self.node.create_subscription(String, result, self.receive_result, 10)
            self.node.create_subscription(String, status, lambda m, r=role: self.receive_status(r, m), 5)
        self.clock = self.node.create_publisher(Clock, "/clock", 1)
        self.timeline = Timeline()
        self.state = self.node.create_publisher(String, STATE, 1)
        self.node.create_timer(0.02, self.send_state)
        threading.Thread(target=rclpy.spin, args=(self.node,), daemon=True).start()

    def send_state(self):
        rec = self.recorder
        p = None
        if rec is not None:
            with rec.lock:
                p = rec.poses[-1] if rec.poses else None
        if p:
            ns, pose = round(p["t"] * 1e9), [p["x"], p["y"], p["yaw"]]
        else:
            ns, pose = 0, [0.0, 0.0, 0.0]
        if self.timeline.accept(ns, pose):
            from rclpy.time import Time
            from rosgraph_msgs.msg import Clock

            self.clock.publish(Clock(clock=Time(nanoseconds=ns).to_msg()))
        # Heartbeats repeat the latest state so late subscribers can bootstrap.
        if ns == self.timeline.ns:
            publish(self.state, [ns, pose])

    def receive_result(self, msg):
        result = json.loads(msg.data)
        self.results[result["id"]] = result

    def receive_status(self, role, msg):
        data = json.loads(msg.data)
        with self.lock:
            if data["seq"] <= self.status.get(role, {}).get("seq", -1):
                return
            data["received"] = time.monotonic()
            self.status[role] = data
            if role == "rmf":
                goal = data["activity"]
                self.activity = None if goal and goal[1] in self.completed else goal
                if data["rejected"]:
                    self.response = dict(success=False, error="RMF dispatch rejected")

    def start_fleet(self):
        from mission_navigation import wait

        def ready():
            return all(
                r in self.status
                and self.status[r]["ready"]
                and self.status[r]["ns"] == 0
                and time.monotonic() - self.status[r]["received"] < 1
                for r in ROLES
            )

        wait(ready, 160, "Federated RMF and Nav2 startup")
        for role in ROLES:
            if self.call(role, "probe") != role:
                raise RuntimeError(f"Unexpected command route for {role}")
        print("Both domains received the spawn state and are ready", flush=True)

    def check_sync(self):
        with self.lock:
            for role in ROLES:
                status = self.status[role]
                lag = max(self.sim_s, self.timeline.ns / 1e9) - status["ns"] / 1e9
                stats = self.clock_stats[role]
                stats["samples"] += 1
                stats["max_lag_s"] = max(stats["max_lag_s"], lag)
                if time.monotonic() - status["received"] > 1 or lag > 1.5:
                    raise RuntimeError(f"Stale {role} clock at {self.sim_s:.3f}s, last ns={status['ns']}")

    def call(self, role, op, arg=None, timeout=6):
        msg = dict(id=uuid.uuid4().hex, op=op, arg=arg)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            publish(self.commands[role], msg)
            for _ in range(10):
                result = self.results.get(msg["id"])
                if result is not None:
                    if "error" in result:
                        raise RuntimeError(result["error"])
                    return result["value"]
                time.sleep(0.01)
        raise TimeoutError(f"{role} {op} acknowledgement")

    def dispatch(self, route):
        self.check_sync()
        if not self.status["nav2"]["costmap"]:
            raise RuntimeError("Nav2 costmap missing after simulation startup")
        self.call("rmf", "dispatch", route)

    def reached(self, execution):
        self.call("rmf", "reached", execution)
        with self.lock:
            self.completed.add(execution)
            if self.activity and self.activity[1] == execution:
                self.activity = None

    def plan(self, scores):
        self.check_sync()
        return self.call("nav2", "plan", scores, timeout=1.5)

    def finish(self):
        from mission_navigation import wait

        # Gazebo has exited. Both relays must acknowledge the exact final pose timestamp.
        with self.recorder.lock:
            final_ns = round(self.recorder.poses[-1]["t"] * 1e9)
        wait(lambda: all(self.status[r]["ns"] == final_ns for r in ROLES), 3, "Final clock convergence")
        self.clock_stats["gazebo"] = vars(self.timeline).copy()
        for role in ROLES:
            result = self.call(role, "finish")
            self.clock_stats[role]["relay"] = result["clock"]
            for name in ARTIFACTS[role]:
                write_json(self.directory / name, result["files"][name])
        write_json(self.directory / "federation.json", self.clock_stats)

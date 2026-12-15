"""Connect the simulated robot to RMF dispatch and the Nav2 global costmap and planner."""
import json
import math
import threading
import time
import uuid

import numpy as np
from PIL import Image
import yaml
import rclpy
from rclpy.action import ActionClient
from rclpy.executors import SingleThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSProfile, DurabilityPolicy
from geometry_msgs.msg import PoseStamped, TransformStamped
from tf2_ros import TransformBroadcaster
from nav_msgs.msg import OccupancyGrid
from nav2_msgs.action import ComputePathToPose
from nav2_msgs.msg import Costmap
from rosgraph_msgs.msg import Clock
from rmf_task_msgs.msg import ApiRequest, ApiResponse
import rmf_adapter
import rmf_adapter.easy_full_control as easy

from mission_scene import write_json


def configure(directory, cfg, *, federated=False):
    nodes = cfg["nodes"]
    names = ["loading", "fork", "detour_in", "detour_out", "rejoin", "bay_entry", "arrival"]
    edges = set()
    for r in ("direct", "bypass"):
        path = cfg["routes"][r] + ["arrival"]
        for a, b in zip(path, path[1:]):
            edges.update(((names.index(a), names.index(b)), (names.index(b), names.index(a))))
    graph = dict(
        building_name="warehouse",
        levels={
            "warehouse": dict(
                vertices=[
                    [*nodes[n], dict(name=n, is_charger=n == "loading", is_holding_point=True)] for n in names
                ],
                lanes=[[a, b, {}] for a, b in sorted(edges)],
            )
        },
    )
    fleet = dict(
        rmf_fleet=dict(
            name="warehouse_mission",
            limits=dict(linear=[0.1, 0.1], angular=[0.45, 0.7]),
            profile=dict(footprint=0.24, vicinity=0.5),
            reversible=False,
            battery_system=dict(voltage=12.0, capacity=2.0, charging_current=1.0),
            mechanical_system=dict(mass=2.15, moment_of_inertia=0.02, friction_coefficient=0.02),
            ambient_system=dict(power=10.0),
            tool_system=dict(power=0.0),
            recharge_threshold=0.2,
            recharge_soc=0.8,
            account_for_battery_drain=False,
            publish_fleet_state=0.25,
            task_capabilities=dict(loop=True, delivery=True),
            finishing_request="nothing",
            responsive_wait=False,
            robots={"robot_1": dict(charger="loading", responsive_wait=False)},
            robot_state_update_frequency=4.0,
        )
    )
    planner = dict(
        planner_server=dict(
            ros__parameters=dict(
                planner_plugins=["GridBased"],
                GridBased=dict(
                    plugin="nav2_navfn_planner::NavfnPlanner",
                    use_astar=True,
                    tolerance=0.05,
                    allow_unknown=False,
                ),
            )
        ),
        global_costmap=dict(
            global_costmap=dict(
                ros__parameters=dict(
                    global_frame="map",
                    robot_base_frame="base_footprint",
                    robot_radius=0.24,
                    resolution=0.05,
                    update_frequency=20.0,
                    publish_frequency=20.0,
                    always_send_full_costmap=True,
                    use_maximum=True,
                    trinary_costmap=False,
                    track_unknown_space=False,
                    plugins=["geometry", "inflation", "advisory"],
                    geometry=dict(plugin="nav2_costmap_2d::StaticLayer", map_topic="/mission/geometry"),
                    inflation=dict(
                        plugin="nav2_costmap_2d::InflationLayer",
                        inflation_radius=0.40,
                        cost_scaling_factor=6.0,
                    ),
                    advisory=dict(plugin="nav2_costmap_2d::StaticLayer", map_topic="/mission/advisory"),
                )
            )
        ),
    )
    if federated:
        planner["planner_server"]["ros__parameters"]["use_sim_time"] = True
        planner["global_costmap"]["global_costmap"]["ros__parameters"]["use_sim_time"] = True
    for name, value in (("fleet", fleet), ("graph", graph), ("planner", planner)):
        (directory / (name + ".yaml")).write_text(yaml.safe_dump(value))


def wait(test, duration, description):
    end = time.monotonic() + duration
    while time.monotonic() < end:
        if test():
            return
        time.sleep(0.015)
    raise TimeoutError(description)


class Navigation(Node):
    def __init__(self, directory, cfg, role="local"):
        super().__init__("mission_robot")
        self.role = role
        self.directory, self.cfg = directory, cfg
        self.pose = [0.0, 0.0, 0.0]
        self.sim_ns = 0
        self.sim_s = 0.0
        self.soc = 0.8
        self.activity = None
        self.task = None
        self.rid = None
        self.response = None
        self.callbacks_log = []
        self.done = False
        self.costmap = None
        self.cost_time = 0.0
        self.lock = threading.RLock()
        self.expiry = None
        self.expired = False
        qos = QoSProfile(depth=1, durability=DurabilityPolicy.TRANSIENT_LOCAL)
        self.clock_pub = self.create_publisher(Clock, "/clock", 10)
        if role in ("local", "rmf"):
            self.request = self.create_publisher(ApiRequest, "/task_api_requests", qos)
            self.create_subscription(ApiResponse, "/task_api_responses", self.on_response, qos)
            self.robot = None
            self.create_timer(0.12, self.update_robot)
        if role in ("local", "nav2"):
            self.geometry = self.create_publisher(OccupancyGrid, "/mission/geometry", qos)
            self.risk = self.create_publisher(OccupancyGrid, "/mission/advisory", qos)
            self.broadcast = TransformBroadcaster(self)
            self.create_subscription(Costmap, "/global_costmap/costmap_raw", self.on_map, 10)
            self.action = ActionClient(self, ComputePathToPose, "/compute_path_to_pose")
            self.base = np.where(np.array(Image.open(directory / "map.pgm"))[::-1, :] > 0, 0, 100).astype(
                "int8"
            )
            self.zeros = np.zeros_like(self.base)
            yy, xx = np.indices(self.base.shape)
            self.x = -2 + (xx + 0.5) * 0.05
            self.y = -3 + (yy + 0.5) * 0.05
            self.send_grid(self.geometry, self.base)
            self.send_grid(self.risk, self.zeros)
            self.create_timer(0.04, self.tick)
        self.executor_thread = SingleThreadedExecutor()
        self.executor_thread.add_node(self)
        threading.Thread(target=self.executor_thread.spin, daemon=True).start()

    def send_grid(self, pub, array):
        m = OccupancyGrid()
        m.header.frame_id = "map"
        m.header.stamp = self.stamp()
        m.info.height, m.info.width = array.shape
        m.info.resolution = 0.05
        m.info.origin.position.x = -2.0
        m.info.origin.position.y = -3.0
        m.info.origin.orientation.w = 1.0
        m.data = array.ravel().tobytes()
        pub.publish(m)

    def stamp(self):
        if self.role == "local":
            return self.get_clock().now().to_msg()
        return rclpy.time.Time(nanoseconds=self.sim_ns).to_msg()

    def relay_state(self, ns, pose):
        # Called by the single-threaded executor only, after monotonic filtering.
        self.sim_ns, self.sim_s, self.pose = ns, ns / 1e9, pose
        self.clock_pub.publish(Clock(clock=self.stamp()))
        if self.role == "nav2":
            self.send_transform()

    def send_transform(self):
        p = self.pose
        tf = TransformStamped()
        tf.header.frame_id = "map"
        tf.child_frame_id = "base_footprint"
        tf.header.stamp = self.stamp()
        tf.transform.translation.x = p[0]
        tf.transform.translation.y = p[1]
        tf.transform.rotation.z = math.sin(p[2] / 2)
        tf.transform.rotation.w = math.cos(p[2] / 2)
        self.broadcast.sendTransform(tf)

    def tick(self):
        if self.role == "local":
            self.send_transform()
            clk = Clock()
            n = round(self.sim_s * 1e9)
            clk.clock.sec, clk.clock.nanosec = divmod(n, 10**9)
            self.clock_pub.publish(clk)
        with self.lock:
            if self.expiry is not None and time.monotonic() >= self.expiry:
                self.send_grid(self.risk, self.zeros)
                self.expiry = None
                self.expired = True

    def update_robot(self):
        with self.lock:
            if self.robot is not None:
                ident = self.activity[1].identifier if self.activity else None
                self.robot.update(easy.RobotState("warehouse", self.pose, self.soc), ident)

    def on_response(self, msg):
        if msg.request_id == self.rid:
            self.response = json.loads(msg.json_msg)

    def on_map(self, msg):
        h, w = msg.metadata.size_y, msg.metadata.size_x
        if (h, w) == self.base.shape:
            self.costmap = np.array(msg.data, dtype=np.uint8).reshape(h, w)
            self.cost_time = time.monotonic()

    def start_fleet(self):
        self.adapter = rmf_adapter.Adapter.make("mission_fleet_adapter")
        if self.adapter is None:
            raise RuntimeError("RMF schedule unavailable")
        self.adapter.node.use_sim_time()
        self.adapter.start()
        config = easy.FleetConfiguration.from_config_files(
            str(self.directory / "fleet.yaml"), str(self.directory / "graph.yaml")
        )
        self.fleet = self.adapter.add_easy_fleet(config)

        def navigate(destination, execution):
            with self.lock:
                xy = list(destination.position)[:2]
                self.goal_id = uuid.uuid4().hex
                self.activity = (xy, execution)
                self.callbacks_log.append(dict(event="navigate", xy=xy, t=self.sim_s))

        def stop(activity):
            with self.lock:
                if self.activity and self.activity[1].identifier.is_same(activity):
                    self.activity = None

        self.callbacks = easy.RobotCallbacks(
            navigate, stop, lambda category, description, execution: execution.finished()
        )
        self.robot = self.fleet.add_robot(
            "robot_1",
            easy.RobotState("warehouse", [0.0, 0.0, 0.0], 0.8),
            config.get_known_robot_configuration("robot_1"),
            self.callbacks,
        )
        if self.robot is None:
            raise RuntimeError("RMF registration failed")
        # A fresh RMF pod has no prior jobs. Reassignment here races registration.
        if self.role == "local":
            self.fleet.more().reassign_dispatched_tasks()
        wait(
            lambda: self.request.get_subscription_count() > 0
            and (self.role == "rmf" or self.planner_ready()),
            45,
            "RMF dispatcher and Nav2 readiness",
        )

    def planner_ready(self):
        return self.costmap is not None and self.action.server_is_ready()

    def dispatch(self, route):
        self.rid = uuid.uuid4().hex
        sequence = self.cfg["routes"][route][1:] + ["arrival"]
        desc = dict(
            category="mission_route",
            phases=[
                dict(activity=dict(category="go_to_place", description=dict(one_of=[dict(waypoint=p)])))
                for p in sequence
            ],
        )
        req = dict(
            type="dispatch_task_request",
            request=dict(
                category="compose",
                fleet_name="warehouse_mission",
                requester="mission_robot",
                unix_millis_request_time=int(self.sim_s * 1000),
                unix_millis_earliest_start_time=int(self.sim_s * 1000),
                description=desc,
            ),
        )
        write_json(self.directory / "task-request.json", req)
        self.request.publish(ApiRequest(request_id=self.rid, json_msg=json.dumps(req)))
        self.task = route

    def reached(self, execution):
        with self.lock:
            if self.activity and self.activity[1] is execution:
                self.callbacks_log.append(dict(event="reached", xy=self.activity[0], t=self.sim_s))
                self.activity = None
                execution.finished()

    def plan(self, scores):
        base = self.costmap.copy()
        delta = (scores["left"]["seconds"] - scores["right"]["seconds"]) if scores else 0.0
        band = (
            (self.x > 13.3)
            & (self.x < 15.3)
            & ((self.y > 0) if delta > 0 else (self.y < 0))
            & (self.base == 0)
        )
        penalty = min(80, round(2 * abs(delta)))
        grid = np.where(band, penalty, 0).astype("int8")
        sent = time.monotonic()
        with self.lock:
            self.expired = False
            self.expiry = sent + 1.5 if penalty else None
            self.send_grid(self.risk, grid)
        wait(
            lambda: self.cost_time > sent and (not penalty or (self.costmap[band] > base[band]).any()),
            1.3,
            "Nav2 advisory update",
        )
        current = self.costmap.copy()

        def pose(x, y, yaw=0.0):
            msg = PoseStamped()
            msg.header.frame_id = "map"
            msg.pose.position.x = float(x)
            msg.pose.position.y = float(y)
            msg.pose.orientation.z = math.sin(yaw / 2)
            msg.pose.orientation.w = math.cos(yaw / 2)
            return msg

        goal = ComputePathToPose.Goal()
        goal.use_start = True
        goal.start = pose(*self.pose)
        goal.goal = pose(*self.cfg["nodes"]["arrival"])
        goal.planner_id = "GridBased"
        f = self.action.send_goal_async(goal)
        wait(f.done, 1.0, "Nav2 goal acknowledgement")
        h = f.result()
        if not h.accepted:
            raise RuntimeError("Nav2 rejected bay plan")
        f = h.get_result_async()
        wait(f.done, 1.0, "Nav2 path")
        out = f.result()
        if out.status != 4 or not out.result.path.poses:
            raise RuntimeError(f"Nav2 failed {out.status} {out.result}")
        waypoints = [[p.pose.position.x, p.pose.position.y] for p in out.result.path.poses]
        with self.lock:
            if penalty and (self.expiry is None or time.monotonic() >= self.expiry):
                raise TimeoutError("Expired bay plan")
        self.plan_proof = dict(
            path=waypoints,
            advisory_cost_occupancy=penalty,
            changed_free_cells=int(np.sum(current > base)),
            occupied_preserved=bool(np.all(current[self.base == 100] >= 254)),
            applied_before_expiry=True,
            ttl_wall_s=1.5,
        )
        self.original_costmap = base
        return waypoints

    def finish(self):
        if self.role in ("local", "rmf"):
            self.finish_fleet()
        if self.role in ("local", "nav2"):
            self.finish_plan()

    def finish_fleet(self):
        wait(lambda: self.response is not None, 5, "RMF task response")
        write_json(
            self.directory / "dispatch.json", dict(response=self.response, callbacks=self.callbacks_log)
        )
        if not self.response.get("success"):
            raise RuntimeError("RMF dispatcher rejected the task")

    def finish_plan(self):
        self.plan_proof["geometric_map_restored"] = bool(np.array_equal(self.costmap, self.original_costmap))
        self.plan_proof["expiry_observed"] = self.expired
        write_json(self.directory / "bay-plan.json", self.plan_proof)
        if not self.plan_proof["geometric_map_restored"] or not self.plan_proof["occupied_preserved"]:
            raise ValueError("Nav2 occupancy or expiry mismatch")

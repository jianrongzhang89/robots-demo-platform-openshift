"""Run without ROS or a cluster. Exercise routing, clock discipline and command replay."""
import json
from types import SimpleNamespace
import threading
import time
import unittest
from unittest.mock import Mock, patch

from build_deck_replay import check_federation
from mission_federation import RemoteNavigation, Results, Timeline, Worker, topics
from run_federated_mission import topology


class TopologyTests(unittest.TestCase):
    def test_single_router_and_disjoint_domains(self):
        args = SimpleNamespace(scenario="quiet-left", rtf=4, identities=None)
        objects = topology(args, "trial")
        pods = {o["metadata"]["labels"]["mission-role"]: o["spec"] for o in objects if o["kind"] == "Pod"}
        self.assertEqual(set(pods), {"gazebo", "rmf", "nav2", "router"})
        configs = next(o["data"] for o in objects if o["kind"] == "ConfigMap")
        service = next(o for o in objects if o["kind"] == "Service")
        self.assertEqual(service["metadata"]["name"], "trial-router")
        self.assertEqual(service["spec"]["ports"][0]["port"], 7447)
        routes = {}
        domains = set()
        for role in ("gazebo", "rmf", "nav2"):
            pod = pods[role]
            self.assertEqual(pod["automountServiceAccountToken"], role == "gazebo")
            runtime, sidecar = pod["containers"]
            self.assertEqual(sidecar["name"], "bridge")
            self.assertEqual(sidecar["command"][-1], f"/mission/{role}.json5")
            cfg = json.loads(configs[role + ".json5"])
            self.assertEqual(cfg["connect"]["endpoints"], ["tcp/trial-router:7447"])
            self.assertFalse(cfg["scouting"]["multicast"]["enabled"])
            plugin = cfg["plugins"]["ros2dds"]
            domains.add(plugin["domain"])
            for container in (runtime, sidecar):
                env = {item["name"]: item["value"] for item in container["env"]}
                self.assertEqual(int(env["ROS_DOMAIN_ID"]), plugin["domain"])
                self.assertEqual(env["CYCLONEDDS_URI"], "file:///mission/cyclonedds.xml")
            self.assertIn(dict(name="MISSION_ROLE", value=role), runtime["env"])
            routes[role] = plugin["allow"]
        self.assertEqual(len(domains), 3)
        self.assertIn('name="lo"', configs["cyclonedds.xml"])
        self.assertIn("<AllowMulticast>false", configs["cyclonedds.xml"])
        for role in ("nav2", "rmf"):
            command, result, status = topics(role)
            self.assertEqual(routes[role]["subscribers"], ["^/mission/state$", f"^{command}$"])
            self.assertEqual(routes[role]["publishers"], [f"^{result}$", f"^{status}$"])
        for sent, received in (("publishers", "subscribers"), ("subscribers", "publishers")):
            self.assertEqual(
                set(routes["gazebo"][sent]), set(routes["nav2"][received] + routes["rmf"][received])
            )


class FederationTests(unittest.TestCase):
    def test_replay_checks_each_relay_against_recorded_pose(self):
        stats = dict(gazebo={"ns": 10**9})
        for role in ("rmf", "nav2"):
            stats[role] = dict(relay=dict(ns=10**9, samples=40), max_lag_s=0.3)
        check_federation(stats, 1.0)
        with self.assertRaisesRegex(ValueError, "Gazebo clock"):
            check_federation(stats, 2.0)
        stats["nav2"]["relay"]["ns"] -= 1
        with self.assertRaisesRegex(ValueError, "nav2"):
            check_federation(stats, 1.0)
        stats["rmf"]["max_lag_s"] = 2.0
        with self.assertRaisesRegex(ValueError, "rmf"):
            check_federation(stats, 1.0)

    def test_duplicate_and_backwards_poses_never_reach_clock_or_tf(self):
        worker = Worker.__new__(Worker)
        worker.nav = Mock(role="nav2")
        worker.timeline = Timeline()
        for n in (0, 10, 10, 4, 0, 12):
            worker.receive_state(SimpleNamespace(data=json.dumps([n, [n, 0, 0]])))
        self.assertEqual([c.args[0] for c in worker.nav.relay_state.call_args_list], [0, 10, 12])
        self.assertEqual(worker.timeline.dropped, 3)
        with self.assertRaises(ValueError):
            worker.timeline.accept(13, [float("nan"), 0, 0])
        self.assertEqual(worker.timeline.ns, 12)

    def test_only_current_goal_completes_and_retry_is_idempotent(self):
        worker = Worker.__new__(Worker)
        worker.nav = Mock(
            role="rmf", lock=threading.RLock(), goal_id="current", activity=([2, 0], "execution")
        )
        results = Results()
        wrong = results.execute(dict(id="a", op="reached", arg="previous"), worker.handle)
        self.assertIn("Obsolete", wrong["error"])
        msg = dict(id="b", op="reached", arg="current")
        self.assertEqual(results.execute(msg, worker.handle), dict(id="b", value=None))
        worker.nav.activity = None
        self.assertEqual(results.execute(msg, worker.handle), dict(id="b", value=None))
        worker.nav.reached.assert_called_once_with("execution")

    def test_lost_request_reuses_same_uuid_and_ignores_foreign_result(self):
        nav = RemoteNavigation.__new__(RemoteNavigation)
        nav.commands = {"nav2": Mock()}
        nav.results = {"another": dict(value="wrong")}
        ids = []

        def deliver(_, msg):
            ids.append(msg["id"])
            if len(ids) == 2:
                nav.results[msg["id"]] = dict(value="path")

        with patch("mission_federation.publish", deliver), patch("mission_federation.time.sleep"):
            self.assertEqual(nav.call("nav2", "plan"), "path")
        self.assertEqual(ids, [ids[0]] * 2)

    def test_stale_feedback_and_duplicate_goals(self):
        nav = RemoteNavigation.__new__(RemoteNavigation)
        nav.lock = threading.RLock()
        nav.status = {}
        nav.completed = {"done"}
        nav.sim_s = 2.0
        nav.timeline = Timeline()
        nav.clock_stats = {r: dict(samples=0, max_lag_s=0.0) for r in ("rmf", "nav2")}

        def status(seq, goal, ns):
            return SimpleNamespace(
                data=json.dumps(dict(seq=seq, activity=[[1, 0], goal], rejected=False, ns=ns))
            )

        nav.receive_status("rmf", status(3, "done", 2_000_000_000))
        nav.receive_status("rmf", status(2, "prior", 1))
        self.assertIsNone(nav.activity)
        nav.receive_status("nav2", status(3, None, 2_000_000_000))
        nav.check_sync()
        nav.status["rmf"]["received"] = time.monotonic() - 2
        with self.assertRaisesRegex(RuntimeError, "Stale rmf"):
            nav.check_sync()
        nav.receive_status("rmf", status(4, "next", 2_000_000_000))
        nav.receive_status("nav2", status(4, None, 1))
        with self.assertRaisesRegex(RuntimeError, "Stale nav2"):
            nav.check_sync()

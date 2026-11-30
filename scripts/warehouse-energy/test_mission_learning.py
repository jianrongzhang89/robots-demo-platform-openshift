"""Regression checks for the forced-action experiment and its decision cutoffs."""
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from PIL import Image

from mission_audit import check_bay_resets, observations
from mission_scene import FIXTURE, SOURCE, build, cart_y, cases, release_times, speed_limit, write_json
from mission_pilot import SHARDS, shard_plan
from mission_early import SPLIT, assigned
from mission_sizing import group_signature, make_splits, validate_splits
from build_mission_examples import assemble, crossing_snapshot


class MissionLearningTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(FIXTURE.read_text())

    def test_paired_actions_keep_external_conditions_fixed(self):
        direct, bypass, left, right = cases(17)
        self.assertEqual((direct.traffic, direct.side, direct.slow_side),
                         (bypass.traffic, bypass.side, bypass.slow_side))
        self.assertEqual((left.traffic, left.route, left.slow_side), (right.traffic, right.route, right.slow_side))
        self.assertNotEqual(left.side, right.side)
        for release in release_times(self.cfg, 17):
            self.assertEqual(cart_y(0, release, -1.3, "busy"), 0)
            self.assertEqual(cart_y(release+4, release, -1.3, "busy"), -1.3)
            self.assertEqual(cart_y(0, release, -1.3, "clear"), -1.3)
        self.assertEqual(speed_limit(self.cfg, "right", 14, -.6), self.cfg["slow_speed_mps"])
        self.assertEqual(speed_limit(self.cfg, "left", 14, -.6), self.cfg["speed_mps"])
        self.assertEqual(speed_limit(self.cfg, "right", 12, -.6), self.cfg["speed_mps"])

    def test_mask_admits_both_bay_sides_and_only_the_chosen_aisle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for route in ("direct", "bypass"):
                build(self.cfg, SOURCE, root, route, "left", "clear", 17, 4)
                with Image.open(root/"map.pgm") as img:
                    def pixel(x, y):
                        return img.getpixel((int((x+2)/.05), img.height-1-int((y+3)/.05)))
                    self.assertGreater(pixel(14.45, .72), 0)
                    self.assertGreater(pixel(14.45, -.72), 0)
                    self.assertEqual(pixel(14.45, 0), 0)
                    self.assertEqual(pixel(7, 2) > 0, route == "bypass")
                    self.assertEqual(pixel(7, 0) > 0, route == "direct")

    def test_audit_rejects_post_decision_pixels_and_incomplete_rgbd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root/"world.sdf").write_text('<sdf><world><model name="crossing_camera"><pose>0 0 2 0 1 0</pose></model>'
                '<model name="robot_1"><link name="camera_link"><pose>0.1 0 0.1 0 0 0</pose></link></model></world></sdf>')
            k = [1., 0., 1., 0., 1., 1., 0., 0., 1.]
            write_json(root/"calibration.json", {name: dict(t=0., width=2, height=2, K=k) for name in ("fixed", "onboard")})
            Image.fromarray(np.arange(12, dtype=np.uint8).reshape(2, 2, 3)).save(root/"pixels.png")
            np.save(root/"depth.npy", np.ones((2, 2), dtype=np.float32))
            times = {"dispatch": 1., "bay_entry": 2.}
            captures = {}
            for name, cutoff in times.items():
                streams = ["fixed"] if name == "dispatch" else ["rgb", "depth"]
                frames = [dict(stream=s, t=t, file="depth.npy" if s == "depth" else "pixels.png")
                          for s in streams for t in (cutoff-.5, cutoff-.25, cutoff)]
                captures[name] = dict(cutoff_s=cutoff, frames=frames)
            t = np.arange(0, 2.05, .05)
            poses = {k: np.zeros_like(t) for k in ("x", "y", "z", "yaw", "qx", "qy", "qz")}
            poses.update(t=t, qw=np.ones_like(t))
            energy = dict(sim_s=t, battery_w=np.ones_like(t), soc_fraction=np.ones_like(t))
            def replay():
                write_json(root/"captures.json", captures)
                return observations(root, poses, energy, times, self.cfg)
            self.assertEqual(len(replay()["bay_entry"]["frames"]), 6)
            captures["dispatch"]["frames"][-1]["t"] += .05
            with self.assertRaisesRegex(ValueError, "pre-decision"):
                replay()
            captures["dispatch"]["frames"][-1]["t"] = times["dispatch"]
            captures["bay_entry"]["frames"][-1]["t"] -= .05
            with self.assertRaisesRegex(ValueError, "Unpaired RGB-D"):
                replay()

    def test_reset_clock_participates_in_the_comparison(self):
        state = dict(x_m=0., y_m=0., yaw_rad=0., speed_mps=.1)
        rows = [dict(route="bay_reset", bay_entry=state, bay_entry_s=t) for t in (10., 11.)]
        with self.assertRaisesRegex(ValueError, "clocks"):
            check_bay_resets(rows)

    def test_pilot_has_independent_schedules_and_matched_variants(self):
        jobs = [j for shard in range(SHARDS) for j in shard_plan(shard)]
        aisle = [j for j in jobs if j["task"] == "aisle"]
        bay = [j for j in jobs if j["task"] == "bay"]
        self.assertEqual((len(aisle), len(bay)), (60, 30))
        self.assertEqual(len({group_signature(j["overrides"]) for j in aisle}), 15)
        self.assertEqual(len({group_signature(j["overrides"]) for j in bay}), 5)
        for j in jobs:
            matched = [other for other in jobs if other["pair"] == j["pair"]]
            self.assertEqual(len(matched), 2)
            self.assertEqual(matched[0]["overrides"], matched[1]["overrides"])

    def test_split_rejects_renamed_replay_and_payload_variant(self):
        cfg = {"busy_release_after_dispatch_s":[21., 43.], "payload_kg":0.}
        group = {"id":"traffic-1", "signature":group_signature(cfg)}
        modified = dict(cfg, payload_kg=.5)
        with self.assertRaisesRegex(ValueError, "reused"):
            validate_splits({"train":[group], "later_test":[{"id":"second-name", "signature":group_signature(modified)}]})
        with self.assertRaisesRegex(ValueError, "reused"):
            validate_splits({"train":[group], "later_test":[dict(group, signature="new")]})
        manifest = make_splits({}, .025, .025, 4.)
        self.assertIn("early_regression", manifest)
        self.assertEqual(manifest, make_splits({}, .025, .025, 4.))

    def test_v1_workers_cover_only_frozen_early_groups(self):
        manifest = json.loads(SPLIT.read_text())
        counts = {"early_train": 216, "early_validation": 96, "early_calibration": 240}
        jobs = []
        owners = {}
        for shard in range(10):
            for job in assigned(manifest, shard, 10):
                jobs.append(job)
                self.assertEqual(owners.setdefault(job["group"], shard), shard)
        self.assertEqual(set(job["block"] for job in jobs), set(counts))
        for block, count in counts.items():
            selected = [job for job in jobs if job["block"] == block]
            self.assertEqual(len(selected), count)
            self.assertEqual({job["group"] for job in selected}, {g["id"] for g in manifest["blocks"][block]})
        self.assertEqual(len({job["case"]["name"] for job in jobs}), sum(counts.values()))
        manifest["blocks"]["early_train"][0]["signature"] = "tampered"
        with self.assertRaisesRegex(ValueError, "Frozen physical conditions changed"):
            assigned(manifest, 0, 10)

    def test_adaptation_pairs_cannot_include_reserved_groups(self):
        from compare_mission_versions import probes
        manifest = json.loads(SPLIT.read_text())
        train_blocks = ("adapt_train", "adapt_validation", "adapt_calibration")
        held_blocks = ("later_test", "early_regression")
        def allocations(blocks):
            return [j for i in range(20) for j in assigned(manifest, i, 20, blocks)]
        training, held = allocations(train_blocks), allocations(held_blocks)
        self.assertEqual((len(training), len(held)), (552, 876))
        self.assertFalse({j["group"] for j in training} & {j["group"] for j in held})
        pairs = {j["pair"] for j in training if j["block"] == "adapt_train"}
        self.assertEqual(len(pairs), 108)
        for spec in probes():
            for group in (spec["traffic"], spec["bay"]):
                self.assertIn(group, manifest["blocks"]["later_test"])

    def test_v1_bypass_observation_keeps_the_matched_direct_wait(self):
        from adaptation_labels import enrich
        from unittest.mock import patch
        from mission_scene import ROOT
        identity = json.loads((ROOT/"config/warehouse-energy/mission-serving-v1.json").read_text())["identity"]
        missions=[]
        records={}
        for action,role in (("direct","matched_alternative"),("bypass","v1_policy")):
            missions.append(dict(source=action,raw_sha256=action,inputs={"cutoff_s":15,"frames":[action]},
                result=dict(route=action,delivery_s=200,modeled_wh=.6,pallet_clearance_m=.2)))
            records[action]=dict(identity=identity,executed=action,chosen="bypass",pair="p",group="g",
                cutoff_s=15,mode="served",applied_age_sim_s=.1,role=role)
        pairs=[dict(task="aisle",pair="p",group="g",sources=["direct","bypass"])]
        examples=[dict(metadata=dict(pair="p",task="aisle",acquisition="direct",label_reference="direct"),
                       inputs=missions[0]["inputs"],target={"direct_wait_s":72})]
        def read(path):
            return {"identity":identity} if path.name=="mission-serving-v1.json" else records[path.parent.name]
        with patch("adaptation_labels.read",read), patch("adaptation_labels.table",return_value={"soc_fraction":[.8]}):
            enrich(Path("/raw"),"adapt_train",missions,examples,pairs)
        self.assertEqual(examples[0]["inputs"]["frames"], ["bypass"])
        self.assertEqual(examples[0]["metadata"]["label_reference"], "direct")
        self.assertEqual(examples[0]["target"], {"direct_wait_s":72})

    def test_occupancy_ignores_cart_motion_after_dispatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            trace = "t,x,y\n0.8,5,-0.7\n0.9,5,-0.6\n1.0,5,-0.5\n"
            file = root/"cart-0.csv"
            file.write_text(trace+"1.1,5,-1.3\n")
            before = crossing_snapshot(root, {"crossings_x_m":[5.]}, 1.)
            file.write_text(trace+"1.1,5,0\n")
            self.assertEqual(before, crossing_snapshot(root, {"crossings_x_m":[5.]}, 1.))
            self.assertTrue(before[0]["occupied"])

    def test_bypass_zero_does_not_become_a_direct_wait_target(self):
        jobs = shard_plan(0)[:2]
        missions = [dict(job=j, inputs={}, source=j["case"]["name"], raw_sha256="sha",
                         result=dict(route=j["case"]["route"], modeled_wh=.6,
                                     wait_s=42. if j["case"]["route"] == "direct" else 0.)) for j in jobs]
        examples, pairs = assemble(missions)
        self.assertEqual(len(pairs), 1)
        self.assertEqual([r["target"] for r in examples], [{"direct_wait_s":42.}])


if __name__ == "__main__":
    unittest.main()

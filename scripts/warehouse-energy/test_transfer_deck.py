"""Regression checks for the paired transfer-deck workload."""
import unittest

from mission_audit import read
from mission_scene import FIXTURE, speed_limit
from transfer_deck import PROTOCOL, PHASES, jobs, layouts


class TransferDeckTests(unittest.TestCase):
    def test_assignments_balance_orientation_and_hold_out_whole_layouts(self):
        protocol = read(PROTOCOL)
        seen = set()
        for block in protocol["blocks"]:
            groups = list(layouts(protocol, block))
            ids = {g["group"] for g in groups}
            self.assertTrue(seen.isdisjoint(ids))
            seen.update(ids)
            sides = [g["overrides"].get("transfer_deck", {}).get("side", g["slow_side"]) for g in groups]
            self.assertEqual(sides.count("left"), sides.count("right"))
        for phase, blocks in PHASES.items():
            assigned = [j for i in range(12) for j in jobs(protocol, phase, i, 12)]
            names = {j["case"]["name"] for j in assigned}
            self.assertEqual(len(names), 4 * sum(protocol["blocks"][b][1] for b in blocks))
            self.assertEqual(len(names), len(assigned))

    def test_same_surface_changes_preferred_side_with_payload(self):
        cfg = read(FIXTURE)
        for group in layouts(read(PROTOCOL), "later"):
            cfg.update(group["overrides"])
            deck = cfg["transfer_deck"]
            y = 0.72 if deck["side"] == "left" else -0.72
            cfg["payload_kg"] = 0.0
            self.assertGreater(speed_limit(cfg, "clear", 14.5, y), speed_limit(cfg, "clear", 14.5, -y))
            cfg["payload_kg"] = 0.5
            self.assertLess(speed_limit(cfg, "clear", 14.5, y), speed_limit(cfg, "clear", 14.5, -y))
            self.assertEqual(speed_limit(cfg, "clear", 10, y), cfg["speed_mps"])

    def test_legacy_marked_bay_keeps_its_speed_rule(self):
        cfg = read(FIXTURE)
        for g in layouts(read(PROTOCOL), "legacy"):
            cfg.update(g["overrides"])
            self.assertNotIn("transfer_deck", cfg)
            y = 0.72 if g["slow_side"] == "left" else -0.72
            self.assertEqual(speed_limit(cfg, g["slow_side"], 14.5, y), cfg["slow_speed_mps"])
            self.assertEqual(speed_limit(cfg, g["slow_side"], 14.5, -y), cfg["speed_mps"])


if __name__ == "__main__":
    unittest.main()

"""Control regressions for absent inputs, identity checking and battery feasibility on the flat fixture."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from io import BytesIO

from mission_client import Client, encode_request, select_aisle

ROOT = Path(__file__).resolve().parents[2]
POLICY = json.loads((ROOT / "config/warehouse-energy/mission-serving-v1.json").read_text())


class MotionTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(
            soc_fraction=0.8,
            payload_kg=0.5,
            pose_s=10.0,
            energy_sample_s=10.0,
            crossings=[dict(occupied=True)] * 2,
        )
        self.obs = dict(
            cutoff_s=10.0,
            telemetry=self.state,
            frames=[dict(stream="fixed", file=f"f{i}", t=t) for i, t in enumerate((9.0, 10.0))],
        )

    def test_cost_selector_reserve_and_deadline_also_apply_to_fallback(self):
        self.assertEqual(select_aisle(POLICY, self.state, {})["selected"], "direct")
        for state, policy in (
            (dict(self.state, soc_fraction=0.205), POLICY),
            (self.state, dict(POLICY, deadline_s=10.0)),
        ):
            self.assertIsNone(select_aisle(policy, state, {})["selected"])
            self.assertIsNone(
                select_aisle(policy, state, {"predictions": {"direct": {"seconds": 0.0, "upper_s": 42.0}}})[
                    "selected"
                ]
            )

    def test_stale_future_or_missing_clips_do_not_reach_transport(self):
        for times in ((7.0, 8.0), (9.0, 11.0), (9.0,)):
            obs = dict(self.obs, frames=[dict(stream="fixed", file=str(t), t=t) for t in times])
            with self.assertRaises(ValueError):
                encode_request("aisle", obs, {"direct": {}}, lambda _: self.fail("read stale pixels"))

    def test_unpaired_depth_rejected(self):
        times = [("rgb", 9.0), ("rgb", 10.0), ("depth", 9.0), ("depth", 9.9)]
        obs = dict(self.obs, frames=[dict(stream=s, t=t, file=str(i)) for i, (s, t) in enumerate(times)])
        with self.assertRaisesRegex(ValueError, "unpaired_depth"):
            encode_request("bay", obs, {}, lambda _: b"")

    def test_mismatched_response_identity_falls_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "token"
            token.write_text("fixture")
            with patch("mission_client.ssl.create_default_context", return_value=None):
                client = Client(POLICY["identity"], cafile=token, token_file=token)
            with patch("mission_client.urllib.request.urlopen", return_value=BytesIO(b'{"identity":{}}')):
                result = client.predict("aisle", self.obs, {"direct": {}}, lambda _: b"image")
            self.assertEqual((result["mode"], result["reason"]), ("fallback", "wrong_response_identity"))

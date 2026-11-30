"""Check the two live KServe endpoints against checkpoint replay on transfer-deck validation frames."""
import argparse
import json
from pathlib import Path
from statistics import median
import zipfile
from compare_mission_versions import requests
from mission_audit import read, require
from mission_client import Client, ENDPOINT
from mission_scene import write_json


def reference(bundle, parent, child):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/mission-learning"))
    import torch
    from deck_model import features, forecast
    from model import MissionModel
    from train import sha

    torch.set_num_threads(2)
    m = MissionModel().eval()
    result = {}
    for version, path in (("v1", parent), ("v3", child)):
        saved = torch.load(path, map_location="cpu", weights_only=True)
        m.load_state_dict(saved["state_dict"])
        data = features(m, bundle)
        records = {}
        for row, seconds in zip(data[2], forecast(m.heads["bay"], data, version)):
            meta = row["metadata"]
            records.setdefault(meta["pair"], {})[meta["side"]] = dict(
                seconds=seconds, upper_s=seconds + saved["bounds"]["bay"]["upper_offset_s"]
            )
        result[version] = dict(sha256=sha(path), pairs=records)
    return result


def check(bundle, ids, refs):
    result = {}
    for version, identity in ids.items():
        require(refs[version]["sha256"] == identity["model_sha256"], "Incorrect reference")
        client = Client(identity, ENDPOINT.replace("warehouse-mission-v1", "warehouse-mission-" + version))
        rows = []
        with zipfile.ZipFile(bundle) as z:
            for pair, task, obs, candidates in requests(z):
                response = client.predict(task, obs, candidates, z.read)
                require(response["mode"] == "served", str(response))
                expected = refs[version]["pairs"][pair]
                diff = max(
                    abs(expected[s][k] - response["predictions"][s][k]) for s in expected for k in expected[s]
                )
                rows.append(dict(pair=pair, latency_ms=response["latency_ms"], max_difference_s=diff))
        times = sorted(r["latency_ms"] for r in rows)
        result[version] = dict(
            rows=rows,
            p95_ms=times[(95 * len(rows) + 99) // 100 - 1],
            median_ms=median(times),
            max_difference_s=max(r["max_difference_s"] for r in rows),
        )
        require(
            result[version]["max_difference_s"] <= 0.003 and result[version]["p95_ms"] <= 250,
            "Endpoint differs from checkpoint or latency target",
        )
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["reference", "check"])
    for name in ("bundle", "first", "second", "output"):
        p.add_argument(name, type=Path)
    a = p.parse_args()
    result = (
        reference(a.bundle, a.first, a.second)
        if a.action == "reference"
        else check(a.bundle, read(a.first), read(a.second))
    )
    write_json(a.output, result)

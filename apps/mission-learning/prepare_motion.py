"""Freeze the local fallback from early training only and copy the registered serving identity."""
import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path
from statistics import median
from render_serving import ROOT, V1, render


def prepare(dataset, raw, destination):
    manifest = json.loads((V1 / "dataset.json").read_text())["blocks"]["early_train"]
    p = dataset / "early_train/examples.jsonl"
    if hashlib.sha256(p.read_bytes()).hexdigest() != manifest["index_sha256"]:
        raise ValueError("Training index differs from the release")
    ex = [json.loads(s) for s in p.read_text().splitlines()]
    fit = json.loads((V1 / "fit.json").read_text())
    energy = json.loads((ROOT.parents[1] / "config/warehouse-energy/fixture-v1.json").read_text())["energy"]
    bay_budget = max(r["target"]["extra_bay_s"] for r in ex if r["metadata"]["task"] == "bay")
    pairs_file = dataset / "early_train/pairs.jsonl"
    if hashlib.sha256(pairs_file.read_bytes()).hexdigest() != manifest["pairs_sha256"]:
        raise ValueError("Training pairs differ from the release")
    pairs = {r["pair"]: r for r in map(json.loads, pairs_file.read_text().splitlines())}
    payloads = {}
    for load, ref in fit["physics"].items():
        waits = defaultdict(list)
        durations = defaultdict(list)
        for row in ex:
            state = row["inputs"]["telemetry"]
            if row["metadata"]["task"] != "aisle" or state["payload_kg"] != float(load):
                continue
            waits["".join("1" if c["occupied"] else "0" for c in state["crossings"])].append(
                row["target"]["direct_wait_s"]
            )
            for path in pairs[row["metadata"]["pair"]]["sources"]:
                m = json.loads((raw / path / "examples.json").read_text())["outcomes"]
                durations[m["route"]].append(m["delivery_s"] - m["wait_s"])
        worst = max(max(v) for v in waits.values())
        payloads[load] = dict(
            **ref,
            queue_wait={k: dict(seconds=median(v), upper_s=max(v)) for k, v in waits.items()},
            unknown_wait=dict(seconds=worst, upper_s=worst),
            clear_duration_s={k: max(v) for k, v in durations.items()},
            return_wh=ref["bypass_wh"] + ref["idle_w"] * bay_budget / 3600
        )
    result = dict(
        capacity_wh=energy["nominal_battery_wh"],
        reserve_fraction=energy["minimum_soc_after_mission_and_charger"],
        deadline_s=energy["deadline_one_way_s"],
        bay_budget_s=bay_budget,
        payloads=payloads,
        training_index_sha256=manifest["index_sha256"],
        identity=json.loads(render()["items"][0]["data"]["identity.json"]),
    )
    destination.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("dataset", type=Path)
    p.add_argument("raw", type=Path)
    p.add_argument("output", type=Path)
    a = p.parse_args()
    prepare(a.dataset, a.raw, a.output)

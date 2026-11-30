"""Reaudit pilot attempts and export decision-time inputs, paired outcomes and group IDs."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import tempfile
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

from mission_audit import (artifact_hashes, audit_trial, check_bay_resets, compare, read, require,
                           sha, table)
from mission_pilot import SHARDS, shard_plan
from mission_scene import FIXTURE, Mission, write_json
from mission_sizing import design_next_collection, group_signature


def crossing_snapshot(directory, config, start):
    """Only observations available to the crossing controller by dispatch time."""
    crossings = []
    for i, x in enumerate(config["crossings_x_m"]):
        trace = table(directory/f"cart-{i}.csv")
        t = trace["t"]
        before = t <= start
        y, t = trace["y"][before], t[before]
        require(len(t) > 1 and start - t[-1] <= .2, "Stale crossing telemetry")
        occupied = np.abs(y) < .65
        transitions = np.flatnonzero(occupied[1:] != occupied[:-1]) + 1
        since = t[transitions[-1]] if len(transitions) else t[0]
        crossings.append(dict(crossing_x_m=x, observed_s=float(t[-1]), occupied=bool(occupied[-1]),
                              seconds_in_state=float(t[-1]-since)))
    return crossings


def verify_schedule(directory, cfg, case, trace_end):
    """Test the actual cart trajectory, including the five distinct quiet schedules."""
    world = ET.parse(directory/"world.sdf")
    mass = world.findtext(".//model[@name='robot_1']/link[@name='payload']/inertial/mass", default="0")
    require(float(mass) == cfg["payload_kg"], "Simulated payload does not match the planned load")
    for i, release in enumerate(cfg["busy_release_after_dispatch_s"]):
        size = world.findtext(f".//model[@name='cart_{i}']/link/visual/geometry/box/size")
        require(abs(float(size.split()[0])-cfg.get("cart_lengths_m", [.48, .48])[i]) < 1e-6,
                "Visible cart size differs from the schedule")
        trace = table(directory/f"cart-{i}.csv")
        t = trace["t"]-cfg["dispatch_s"]
        expected = np.full(t.shape, cfg["cart_park_y_m"])
        if case.traffic == "busy":
            expected *= 1-np.clip((t+6)/6, 0, 1)+np.clip((t-release)/4, 0, 1)
        require(trace["t"][-1] >= trace_end-.15 and np.max(np.abs(trace["y"]-expected)) < .02,
                "Measured cart motion differs from the frozen pilot schedule")


def visible_cart_width(path):
    """Measure the first blue cart in the dispatch image for fixture QA only."""
    with Image.open(path) as image:
        rgb = np.asarray(image.convert("RGB"), dtype=float)
    red, green, blue = rgb[:, :rgb.shape[1]//2, :].transpose(2, 0, 1)
    mask = (blue > 90) & (blue > 1.4*red) & (green > 1.25*red) & (blue > green)
    _, columns = np.where(mask)
    require(len(columns) > 0, "First cart is missing from the pre-dispatch clip")
    return int(np.ptp(columns))+1


def load_attempts(root, expected_shards=None, split_sha=None):
    missions, attempts = [], []
    first_seed = read(root/"shard-0"/"plan.json").get("first_seed")
    baseline_code = None
    runtime_hashes = None
    for n in range(SHARDS if expected_shards is None else len(expected_shards)):
        shard = root/f"shard-{n}"
        plan = read(shard/"plan.json")
        jobs = shard_plan(n, first_seed) if expected_shards is None else expected_shards[n]
        require(plan["jobs"] == jobs and plan["shard"] == n and plan.get("first_seed") == first_seed and
                plan["fixture_sha256"] == sha(FIXTURE), "Unexpected acquisition plan")
        if expected_shards is not None:
            require(plan["split_sha256"] == split_sha and plan["workers"] == len(expected_shards),
                    "Unexpected frozen allocation")
        if baseline_code is None:
            baseline_code = plan["code_sha256"]
        require(baseline_code == plan["code_sha256"], "Acquisition code differs between shards")
        records = defaultdict(list)
        for file in sorted(shard.glob("*.receipt.json")):
            receipt = read(file)
            require(receipt["directory"] == file.name.removesuffix(".receipt.json"), "Attempt ID mismatch")
            records[receipt["mission"]].append(receipt)
            attempts.append(dict(shard=n, **receipt))
        require(set(records) == {j["case"]["name"] for j in jobs}, "Missing or unexpected pilot missions")
        for job in jobs:
            case = Mission(**job["case"])
            good = [r for r in records[case.name] if r["status"] == "accepted"]
            require(len(good) == 1, "Expected one accepted attempt for " + case.name)
            run = shard/good[0]["directory"]
            design, cfg = read(run/"design.json"), read(run/"effective-fixture.json")
            require(sha(run/"artifacts-sha256.json") == good[0]["raw_sha256"] and
                    artifact_hashes(run) == read(run/"artifacts-sha256.json"), "Raw artifact digest mismatch")
            require(cfg == read(FIXTURE) | job["overrides"] and
                    sha(run/"effective-fixture.json") == design["effective_fixture_sha256"], "Fixture mismatch")
            require(all(design[k] == job[k] for k in ("group", "pair", "task")) and
                    design["payload_kg"] == cfg["payload_kg"] and design["collector_sha256"] == baseline_code["mission_pilot.py"],
                    "Attempt conditions differ from the pilot design")
            hashes = (design["source_sha256"], design["plugin_sha256"], design["fixture_sha256"],
                      design["code_sha256"])
            if runtime_hashes is None:
                runtime_hashes = hashes
            require(hashes == runtime_hashes and design["fixture_sha256"] == plan["fixture_sha256"],
                    "Robot, energy meter or acquisition source changed")
            result = audit_trial(run, cfg, case, job["seed"])
            if result["wait_s"] > 0:
                power = table(run/"energy.csv")
                stopped = np.zeros(power["sim_s"].shape, dtype=bool)
                events = read(run/"events.json")
                for stop in (e for e in events if e["event"] == "stop"):
                    release = next(e for e in events if e["event"] == "release" and e["crossing"] == stop["crossing"])
                    stopped |= (power["sim_s"] >= stop["t"]+.5) & (power["sim_s"] < release["t"])
                require(stopped.any(), "Wait has no stationary power samples")
                result["idle_w"] = float(np.median(power["battery_w"][stopped]))
            examples = read(run/"examples.json")
            verify_schedule(run, cfg, case, result["delivery_s"]+cfg["dispatch_s"])
            decision = "dispatch" if job["task"] == "aisle" else "bay_entry"
            inputs = examples["inputs"][decision]
            if decision == "dispatch":
                inputs["telemetry"]["crossings"] = crossing_snapshot(run, cfg, inputs["cutoff_s"])
                result["cart_width_px"] = visible_cart_width(run/inputs["frames"][-1]["file"])
            else:
                inputs["candidate_waypoints_xy_m"] = [cfg["nodes"][case.side+k] for k in ("_in", "_out")]
            for frame in inputs["frames"]:
                frame["file"] = (run.relative_to(root)/frame["file"]).as_posix()
            missions.append(dict(job=job, inputs=inputs, result=result, source=run.relative_to(root).as_posix(),
                                 raw_sha256=good[0]["raw_sha256"]))
    return missions, attempts


def assemble(missions):
    pairs, clears, layouts = defaultdict(list), {}, defaultdict(list)
    for m in missions:
        j = m["job"]
        pairs[j["pair"]].append(m)
        if j["task"] == "bay":
            layouts[j["group"]].append(m["result"])
            if j["regime"] == "clear":
                clears[j["group"], j["case"]["side"]] = m
    for rows in layouts.values():
        check_bay_resets(rows)
    examples, contrasts = [], []
    for pair, arms in sorted(pairs.items()):
        j = arms[0]["job"]
        require(len(arms) == 2 and arms[1]["job"]["overrides"] == j["overrides"], "Unmatched pair")
        meta = dict(group=j["group"], pair=pair, regime=j["regime"], task=j["task"],
                    payload_kg=j["overrides"]["payload_kg"], signature=group_signature(j["overrides"]))
        if j["task"] == "aisle":
            direct, bypass = sorted(arms, key=lambda m: m["result"]["route"] != "direct")
            require((direct["result"]["route"], bypass["result"]["route"]) == ("direct", "bypass"), "Wrong aisle pair")
            wh = {m["result"]["route"]: m["result"]["modeled_wh"] for m in arms}
            contrasts.append(dict(**meta, direct_minus_bypass_wh=wh["direct"]-wh["bypass"],
                                  modeled_wh=wh, direct_wait_s=direct["result"]["wait_s"],
                                  observed_idle_w=direct["result"].get("idle_w"),
                                  visible_cart_width_px=direct["result"].get("cart_width_px"),
                                  sources=[m["source"] for m in arms]))
            labeled = [(direct, direct["result"]["wait_s"], "direct_wait_s", direct)]
        else:
            require({m["result"]["side"] for m in arms} == {"left", "right"}, "Wrong bay pair")
            bay = {m["result"]["side"]: m["result"]["bay_s"] for m in arms}
            contrasts.append(dict(**meta, left_minus_right_s=bay["left"]-bay["right"], bay_s=bay,
                                  sources=[m["source"] for m in arms]))
            labeled = []
            for m in arms:
                reference = clears[j["group"], m["result"]["side"]]
                labeled.append((m, m["result"]["bay_s"]-reference["result"]["bay_s"], "extra_bay_s", reference))
        for m, value, target, reference in labeled:
            examples.append(dict(metadata=dict(**meta, acquisition=m["source"], raw_sha256=m["raw_sha256"],
                                               label_reference=reference["source"]),
                                 inputs=m["inputs"], target={target: value}))
    return examples, contrasts


def reconcile(root):
    """Run the original four decisions through the same label assembly as the pilot."""
    smoke, controls = root/"smoke-17", root/"controls-17"
    actual = compare(smoke, controls)
    saved = read(root.parent/"scorecard.json")
    rows = []
    for series, label, task, regime, pair in (
            (smoke, "aisle", "aisle", "busy", "aisle"),
            (smoke, "bay", "bay", saved["bay"][0]["slow_side"], "marked"),
            (controls, "clear", "bay", "clear", "reference")):
        for suffix in (("direct", "bypass") if task == "aisle" else ("left", "right")):
            run = series/f"{label}-{suffix}"
            d = read(run/"design.json")
            result = next(r for r in read(series/"label-audit.json")["trials"] if r["mission"] == d["mission"])
            rows.append(dict(job=dict(task=task, regime=regime, pair=pair, group=task, case={"side":d["side"]},
                                      overrides={"payload_kg": d["payload_kg"]}), inputs={}, result=result,
                             source=run.name, raw_sha256=sha(run/"artifacts-sha256.json")))
    examples, contrasts = assemble(rows)
    busy = next(c for c in contrasts if c["task"] == "aisle")
    checks = {route+"_wh": abs(busy["modeled_wh"][route]-saved["aisle"]["busy"][route+"_wh"])
              for route in ("direct", "bypass")}
    checks["wait_s"] = abs(busy["direct_wait_s"]-saved["aisle"]["busy"]["direct_wait_s"])
    for row in examples:
        if row["metadata"]["pair"] == "marked":
            side = row["metadata"]["acquisition"].removeprefix("bay-")
            checks[side+"_bay_extra_s"] = abs(row["target"]["extra_bay_s"]-saved["bay"][0]["extra_over_clear_s"][side])
    require(actual["status"] == "pass" and max(checks.values()) < 1e-6, "First milestone label reconciliation failed")
    return dict(status="pass", absolute_differences=checks)


def jsonl(path, rows):
    with path.open("w") as file:
        for row in rows:
            file.write(json.dumps(row, allow_nan=False, separators=(",", ":"))+"\n")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("raw", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--milestone-root", type=Path)
    args = p.parse_args()
    if args.output.exists():
        p.error("Use a fresh output directory")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        staged = Path(tmp)/"dataset"
        staged.mkdir()
        missions, attempts = load_attempts(args.raw)
        examples, contrasts = assemble(missions)
        stats, splits = design_next_collection(contrasts, attempts, missions)
        if args.milestone_root:
            stats["milestone_reconciliation"] = reconcile(args.milestone_root)
        jsonl(staged/"examples.jsonl", examples)
        jsonl(staged/"pairs.jsonl", contrasts)
        jsonl(staged/"attempts.jsonl", attempts)
        write_json(staged/"split-manifest.json", splits)
        stats["dataset_sha256"] = {p.name: sha(p) for p in sorted(staged.iterdir())}
        write_json(staged/"pilot-summary.json", stats)
        staged.rename(args.output)


if __name__ == "__main__":
    main()

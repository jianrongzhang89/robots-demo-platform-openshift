"""Evaluate frozen policies on measured matched alternatives and bootstrap independent mission groups."""
from collections import defaultdict
import io
import json
from statistics import mean
import zipfile

import numpy as np
from PIL import Image
import torch

from adapt_model import hashes, pack, predictions
from model import MissionModel, TASKS
from mission_client import select_aisle


def visible_side(archive, obs):
    frame = next(f for f in reversed(obs["frames"]) if f["stream"] == "rgb")
    rgb = np.asarray(Image.open(io.BytesIO(archive.read(frame["file"]))).convert("RGB"), dtype=float)
    r, g, b = rgb.transpose(2, 0, 1)
    orange = (r > 110) & (r > 1.65 * g) & (g > 1.5 * b)
    left, right = [float(np.mean(half)) for half in np.hsplit(orange, 2)]
    return "left" if left < right and right > 0.005 else "right"


def evaluate_block(bundle, paths, policy):
    model = MissionModel().eval()
    parent = torch.load(paths["v1"], map_location="cpu", weights_only=True)
    model.load_state_dict(parent["state_dict"])
    prefix = hashes(model)["prefix"]
    data, pairs = pack(model, bundle, anchored=True)
    pred = {}
    targets = defaultdict(dict)
    for arm, path in paths.items():
        saved = torch.load(path, map_location="cpu", weights_only=True)
        model.load_state_dict(saved["state_dict"])
        if hashes(model)["prefix"] != prefix:
            raise ValueError("Cached prefix differs")
        forecasts = predictions(model, arm, data)
        estimates = defaultdict(dict)
        for task, rows in forecasts.items():
            for row in rows:
                targets[row["pair"]][row["candidate"]] = row["actual_s"]
                seconds = row["predicted_s"]
                estimates[row["pair"]][row["candidate"]] = dict(
                    seconds=seconds, upper_s=seconds + saved["bounds"][task]["upper_offset_s"]
                )
        pred[arm] = estimates
    dispatch = {r["metadata"]["pair"]: r["inputs"] for r in data["aisle"][3]}
    anchors = {
        r["metadata"]["pair"]: r["inputs"]
        for r in data["bay"][3]
        if r["inputs"]["candidate_waypoints_xy_m"][0][1] > 0
    }
    results = []
    with zipfile.ZipFile(bundle) as archive:
        for p in pairs:
            key = p["pair"]
            task = p["task"]
            outcomes = p["outcomes"]
            choices = {}
            forecasts = {a: v[key] for a, v in pred.items()}
            if task == "aisle":
                state = dispatch[key]["telemetry"]
                selected = {}
                for arm, forecast in {**forecasts, "local_queue": {}}.items():
                    selection = select_aisle(policy, state, {"predictions": forecast})
                    selected[arm] = selection
                    choices[arm] = selection["selected"]
                ref = policy["payloads"][str(p["payload_kg"])]
                valid = [k for k, v in selected["v2"]["candidates"].items() if v["feasible"]]
                if len(valid) != 2:
                    raise ValueError(
                        "Comparative workload contains a constrained or deferred action; adjudicate the pair"
                    )
                choices["shortest"] = "direct"
                choices["earliest_arrival"] = min(
                    valid,
                    key=lambda route: ref["clear_duration_s"][route]
                    + (forecasts["v2"]["direct"]["seconds"] if route == "direct" else 0),
                )
                costs = p["modeled_wh"]
            else:
                choices = {
                    a: min(("left", "right"), key=lambda side: f[side]["seconds"])
                    for a, f in forecasts.items()
                }
                choices["visible_marker"] = visible_side(archive, anchors[key])
                choices["fixed_right"] = "right"
                costs = p["bay_s"]
            metrics = {
                a: dict(
                    action=choice,
                    cost=costs[choice],
                    regret=costs[choice] - min(costs.values()),
                    **outcomes[choice]
                )
                for a, choice in choices.items()
            }
            results.append(
                dict(
                    group=p["group"],
                    pair=key,
                    task=task,
                    regime=p["regime"],
                    payload_kg=p["payload_kg"],
                    actual_costs=costs,
                    observed_extra_s=targets[key],
                    forecasts=forecasts,
                    policies=metrics,
                )
            )
    return results


def contrast(rows, task, a, b, seed):
    """Positive values mean b costs less than a; preserve repeated payloads and marker placements."""
    grouped = defaultdict(list)
    for r in rows:
        grouped[r["group"]].append(r)
    strata = defaultdict(list)
    for group, samples in sorted(grouped.items()):
        d = mean(r["policies"][a]["cost"] - r["policies"][b]["cost"] for r in samples)
        strata[samples[0]["regime"] if task == "aisle" else "all"].append(d)
    rng = np.random.default_rng(seed)
    draws = sum(
        np.asarray(values)[rng.integers(0, len(values), size=(10000, len(values)))].sum(axis=1)
        for values in strata.values()
    ) / len(grouped)
    delta = sum(sum(v) for v in strata.values()) / len(grouped)
    return dict(
        mean_gain=delta,
        ci95=np.quantile(draws, [0.025, 0.975]).tolist(),
        groups=len(grouped),
        pairs=len(rows),
        changed=sum(r["policies"][a]["action"] != r["policies"][b]["action"] for r in rows),
    )


def summarize(blocks, gates, seed):
    summary = {}
    for block, records in blocks.items():
        summary[block] = {}
        for task in TASKS:
            rows = [r for r in records if r["task"] == task and (task == "aisle" or r["regime"] != "clear")]
            policies = rows[0]["policies"].keys()
            score = {}
            for a in policies:
                vals = [r["policies"][a] for r in rows]
                score[a] = dict(
                    mean_cost=mean(x["cost"] for x in vals),
                    mean_regret=mean(x["regret"] for x in vals),
                    cheapest_actions=sum(x["regret"] == 0 for x in vals),
                    mean_duration_s=mean(x["duration_s"] for x in vals),
                    minimum_soc=min(x["minimum_soc"] for x in vals),
                    minimum_pallet_clearance_m=min(x["clearance_m"] for x in vals),
                    deadline_misses=sum(x["duration_s"] > 900 for x in vals),
                )
                if a in rows[0]["forecasts"]:
                    errors = []
                    group_coverage = defaultdict(list)
                    for r in rows:
                        for side, actual in r["observed_extra_s"].items():
                            forecast = r["forecasts"][a][side]
                            errors.append(abs(forecast["seconds"] - actual))
                            group_coverage[r["group"]].append(actual <= forecast["upper_s"])
                    score[a].update(
                        forecast_mae_s=mean(errors),
                        group_upper_coverage=mean(all(values) for values in group_coverage.values()),
                    )
            entry = dict(
                policies=score,
                versus_v2={a: contrast(rows, task, a, "v2", seed) for a in policies if a != "v2"},
            )
            if task == "bay":
                clear = [r for r in records if r["task"] == "bay" and r["regime"] == "clear"]
                entry["clear_controls"] = contrast(clear, task, "v1", "v2", seed)
            summary[block][task] = entry
    release = {}
    for task, key in (("aisle", "mean_route_regret_wh"), ("bay", "mean_bay_time_s")):
        later = summary["later_test"][task]["versus_v2"]["v1"]
        prior = summary["early_regression"][task]["versus_v2"]["v1"]
        metric = summary["later_test"][task]["policies"]["v2"]
        checks = dict(
            practical_gain=later["mean_gain"] >= gates["minimum_v2_gain"][key],
            positive_interval=later["ci95"][0] > 0,
            early_regression=-prior["mean_gain"] <= gates["maximum_early_regression"][key],
            completed_choices_meet_constraints=metric["minimum_soc"] >= 0.2
            and metric["minimum_pallet_clearance_m"] > 0
            and metric["deadline_misses"] == 0,
        )
        release[task] = dict(checks=checks, passes_numeric_gates=all(checks.values()))
    aisle = summary["later_test"]["aisle"]["policies"]
    short = aisle["shortest"]
    candidate = aisle["v2"]
    return dict(
        blocks=summary,
        release=release,
        thresholds=gates,
        shortest_route_benchmark=dict(
            mean_wh_reduction_fraction=1 - candidate["mean_cost"] / short["mean_cost"],
            mean_time_increase_fraction=candidate["mean_duration_s"] / short["mean_duration_s"] - 1,
        ),
    )


def score(bundles, paths, policy, gates, seed, out):
    blocks = {k: evaluate_block(b, paths, policy) for k, b in bundles.items()}
    (out / "paired-predictions.jsonl").write_text(
        "".join(
            json.dumps(dict(block=k, **r), allow_nan=False) + "\n" for k, rs in blocks.items() for r in rs
        )
    )
    (out / "scorecard.json").write_text(
        json.dumps(summarize(blocks, gates, seed), indent=2, allow_nan=False) + "\n"
    )

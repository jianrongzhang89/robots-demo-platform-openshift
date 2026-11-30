"""Shadow both registered checkpoints on the same inputs and run the prespecified matched deliveries."""
import argparse
import json
import math
from pathlib import Path
from statistics import median
import zipfile

from mission_audit import read, require
from mission_client import Client, ENDPOINT
from mission_early import SPLIT
from mission_scene import write_json

CANDIDATE_ENDPOINT = ENDPOINT.replace("warehouse-mission-v1", "warehouse-mission-v2")


def probes():
    groups = read(SPLIT)["blocks"]["later_test"]
    traffic = {}
    for g in groups:
        if g["task"] == "aisle":
            traffic.setdefault(g["regime"], g)
    layouts = [g for g in groups if g["task"] == "bay"]
    return [
        dict(traffic=t, bay=b, slow_side=side)
        for t, b, side in zip(traffic.values(), layouts, ("left", "right", "left"))
    ]


def requests(bundle):
    rows = [json.loads(line) for line in bundle.read("examples.jsonl").splitlines()]
    ways = {}
    for row in rows:
        if row["metadata"]["task"] == "bay":
            wp = row["inputs"]["candidate_waypoints_xy_m"]
            ways.setdefault(row["metadata"]["pair"], {})["left" if wp[0][1] > 0 else "right"] = {
                "candidate_waypoints_xy_m": wp
            }
    for r in rows:
        obs = dict(r["inputs"])
        wp = obs.pop("candidate_waypoints_xy_m", None)
        if wp and wp[0][1] < 0:
            continue
        meta = r["metadata"]
        yield meta["pair"], meta["task"], obs, ways.get(meta["pair"], {"direct": {}})


def references(args):
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "apps/mission-learning"))
    import torch
    from model import MissionModel, preprocess

    torch.set_num_threads(2)
    from train import sha

    report = {}
    with zipfile.ZipFile(args.bundle) as z, torch.inference_mode():
        for version, file in (("v1", args.parent), ("v2", args.child)):
            model = MissionModel().eval()
            saved = torch.load(file, map_location="cpu", weights_only=True)
            model.load_state_dict(saved["state_dict"])
            predictions = {}
            for key, task, obs, cands in requests(z):
                forecasts = {}
                for side, paths in cands.items():
                    x, s = preprocess(task, dict(obs, **paths), z.read)
                    seconds = model(task, x[None], s[None]).item()
                    forecasts[side] = {
                        "seconds": seconds,
                        "upper_s": seconds + saved["bounds"][task]["upper_offset_s"],
                    }
                predictions[key] = forecasts
            report[version] = dict(sha256=sha(file), predictions=predictions)
    write_json(args.output, report)


def shadow(args):
    clients = {
        "v1": Client(args.identity["v1"]),
        "v2": Client(args.identity["v2"], endpoint=CANDIDATE_ENDPOINT),
    }
    refs = read(args.reference)
    rows = []
    with zipfile.ZipFile(args.bundle) as z:
        for i, (key, task, obs, cands) in enumerate(requests(z)):
            for version in ("v1", "v2") if i % 2 == 0 else ("v2", "v1"):
                result = clients[version].predict(task, obs, cands, z.read)
                require(result["mode"] == "served", str(result))
                require(
                    refs[version]["sha256"] == result["identity"]["model_sha256"], "Shadow identity mismatch"
                )
                error = max(
                    abs(result["predictions"][s][k] - refs[version]["predictions"][key][s][k])
                    for s in cands
                    for k in ("seconds", "upper_s")
                )
                rows.append(
                    dict(
                        pair=key,
                        task=task,
                        version=version,
                        difference_s=error,
                        latency_ms=result["latency_ms"],
                    )
                )
    result = {}
    for v in clients:
        rr = [r for r in rows if r["version"] == v]
        times = sorted(r["latency_ms"] for r in rr)
        result[v] = dict(
            requests=len(rr),
            p95_ms=times[math.ceil(0.95 * len(rr)) - 1],
            median_ms=median(times),
            max_ms=max(times),
            max_difference_s=max(r["difference_s"] for r in rr),
        )
    write_json(args.output, dict(identity=args.identity, metrics=result, rows=rows))
    require(
        all(
            r["p95_ms"] <= 250 and r["max_ms"] <= 1000 and r["max_difference_s"] <= 0.001
            for r in result.values()
        ),
        "Shadow parity or latency failed",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    r = sub.add_parser("reference")
    for key in ("bundle", "parent", "child", "output"):
        r.add_argument(key, type=Path)
    s = sub.add_parser("shadow")
    for key in ("bundle", "reference", "identities", "output"):
        s.add_argument(key, type=Path)
    d = sub.add_parser("drive")
    d.add_argument("index", type=int, choices=range(3))
    d.add_argument("version", choices=["v1", "v2", "geometric"])
    d.add_argument("identities", type=Path)
    d.add_argument("output", type=Path)
    d.add_argument("--rtf", type=float, default=5)
    args = parser.parse_args()
    if args.action == "reference":
        references(args)
    else:
        args.identity = read(args.identities)
        if args.action == "shadow":
            shadow(args)
        else:
            import os, sys, traceback
            from run_mission_motion import main

            spec = probes()[args.index]
            args.scenario = "later-" + spec["traffic"]["regime"] + "-" + args.version
            try:
                main(
                    args,
                    mission_spec=spec,
                    served_identity=args.identity.get(args.version),
                    geometric=args.version == "geometric",
                    served_endpoint=ENDPOINT if args.version == "v1" else CANDIDATE_ENDPOINT,
                )
            except BaseException:
                traceback.print_exc()
                sys.stderr.flush()
                os._exit(1)
            sys.stdout.flush()
            os._exit(0)

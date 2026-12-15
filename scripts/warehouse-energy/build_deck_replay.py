"""Audit the four live deliveries and embed their measured camera and pose evidence in a portable replay."""
import argparse
import base64
import json
from pathlib import Path
import numpy as np
from mission_audit import audit_trial, read, require, sha, table
from mission_scene import Mission, ROOT, write_json
from transfer_deck import layouts, PROTOCOL


def check_federation(stats, final_s):
    final_ns = round(final_s * 1e9)
    require(stats["gazebo"]["ns"] == final_ns > 0, "Gazebo clock differs from pose recording")
    for role in ("rmf", "nav2"):
        relay = stats[role]["relay"]
        require(
            relay["ns"] == final_ns and relay["samples"] > 1 and 0 <= stats[role]["max_lag_s"] <= 1.5,
            f"{role} clock failed to follow Gazebo",
        )


def build(raw, identities, score, output, *, federated=False):
    layout = next(layouts(read(PROTOCOL), "later"))
    records = []
    for load in (0.0, 0.5):
        fixtures = set()
        for version in ("v1", "v3"):
            folder = raw / f"p{int(2*load)}-{version}"
            d = read(folder / "design.json")
            cfg = read(folder / "effective-fixture.json")
            require(
                all(cfg[k] == v for k, v in layout["overrides"].items()) and cfg["payload_kg"] == load,
                "Unexpected demonstration layout",
            )
            fixtures.add(sha(folder / "effective-fixture.json"))
            case = Mission(*(d[k] for k in ("mission", "route", "side", "traffic", "slow_side")))
            actual = audit_trial(folder, cfg, case, d["seed"])
            saved = read(folder / "outcome.json")
            require(
                all(abs(actual[k] - saved[k]) < 1e-8 for k in ("bay_s", "modeled_wh", "delivery_s")),
                "Physical outcome mismatch",
            )
            decisions = read(folder / "decisions.json")
            for row in decisions.values():
                require(
                    row["mode"] == "served"
                    and row["identity"] == identities[version]
                    and row["applied_age_sim_s"] <= 1.5,
                    "Missing timely verified model advice",
                )
            selection = decisions["aisle"]["selection"]
            require(
                selection["selected"] == case.route and selection["candidates"][case.route]["feasible"],
                "Dispatch mismatch",
            )
            plan = read(folder / "bay-plan.json")
            mid = [y for x, y in plan["path"] if 14 < x < 15]
            require(
                mid
                and min(y * (1 if case.side == "left" else -1) for y in mid) > 0.5
                and plan["occupied_preserved"]
                and plan["geometric_map_restored"],
                "Nav2 path differs from driven side",
            )
            dispatch = read(folder / "dispatch.json")
            seq = cfg["routes"][case.route][1:] + ["arrival"]
            reached = []
            for ev in dispatch["callbacks"]:
                if ev["event"] == "reached" and (not reached or ev["xy"] != reached[-1]):
                    reached.append(ev["xy"])
            require(
                dispatch["response"]["success"] and reached == [cfg["nodes"][n] for n in seq],
                "RMF delivery incomplete",
            )
            min_soc = float(min(table(folder / "energy.csv")["soc_fraction"]))
            require(min_soc >= 0.2 and actual["delivery_s"] <= 900, "Deadline or reserve exceeded")
            poses = table(folder / "pose.csv")
            start = actual["bay_entry_s"]
            duration = actual["bay_s"]
            clock = np.append(np.arange(0, duration, 0.3), duration)
            trace = (
                np.column_stack(
                    (
                        clock,
                        np.interp(start + clock, poses["t"], poses["x"]),
                        np.interp(start + clock, poses["t"], poses["y"]),
                    )
                )
                .round(4)
                .tolist()
            )
            obs = read(folder / "examples.json")["inputs"]["bay_entry"]
            rgb = next(f for f in reversed(obs["frames"]) if f["stream"] == "rgb")
            records.append(
                dict(
                    version=version,
                    payload=load,
                    deck=cfg["transfer_deck"]["side"],
                    layout=layout["group"],
                    route=case.route,
                    side=case.side,
                    bay_s=duration,
                    delivery_s=actual["delivery_s"],
                    modeled_wh=actual["modeled_wh"],
                    clearance_m=actual["pallet_clearance_m"],
                    minimum_soc=min_soc,
                    predictions=decisions["bay"]["predictions"],
                    rmf_task=dispatch["response"]["state"]["booking"]["id"],
                    nav2_points=len(plan["path"]),
                    cutoff_s=obs["cutoff_s"],
                    frame_sha256=sha(folder / rgb["file"]),
                    trace=trace,
                    frame=base64.b64encode((folder / rgb["file"]).read_bytes()).decode(),
                )
            )
            if federated or (folder / "federation.json").exists():
                stats = read(folder / "federation.json")
                check_federation(stats, poses["t"][-1])
                records[-1]["federation"] = stats
        require(len(fixtures) == 1, "Model versions drove different fixtures")
    write_json(
        output / "deliveries.json",
        [{k: v for k, v in r.items() if k not in ("trace", "frame")} for r in records],
    )
    data = dict(
        runs=records,
        score=score["blocks"]["later"],
        pallet=layout["overrides"]["pallet"],
        marker_x_m=layout["overrides"]["marker_x_m"],
    )
    template = (ROOT / "apps/mission-learning/deck_replay.html").read_text()
    (output / "replay.html").write_text(
        template.replace(
            "__RECORDINGS__", json.dumps(data, allow_nan=False, separators=(",", ":")).replace("<", "\\u003c")
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("raw", "identities", "score", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("--federated", action="store_true", help="Require clock evidence for all four deliveries")
    a = p.parse_args()
    build(a.raw, read(a.identities), read(a.score), a.output, federated=a.federated)

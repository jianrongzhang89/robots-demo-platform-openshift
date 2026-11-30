"""Reconstruct the preselected matched deliveries from physical traces and the RMF and Nav2 records."""
import argparse
from pathlib import Path

from compare_mission_versions import probes
from mission_audit import audit_trial, read, require, sha, table
from mission_scene import Mission, write_json


def audit(raw, identities):
    rows = []
    for index, spec in enumerate(probes()):
        fixtures = set()
        for version in ("v1", "v2", "geometric"):
            path = raw / f"{index}-{version}"
            require(read(path / "frozen-groups.json") == spec, "Incorrect held-out group")
            cfg = read(path / "effective-fixture.json")
            fixtures.add(sha(path / "effective-fixture.json"))
            design = read(path / "design.json")
            case = Mission(
                design["mission"], design["route"], design["side"], design["traffic"], design["slow_side"]
            )
            actual = audit_trial(path, cfg, case, design["seed"])
            recorded = read(path / "outcome.json")
            require(
                abs(actual["modeled_wh"] - recorded["modeled_wh"]) < 1e-9
                and all(v == recorded[k] for k, v in actual.items() if k != "modeled_wh"),
                "Physical outcomes changed during independent readback",
            )
            dec = read(path / "decisions.json")
            require(
                dec["aisle"]["selection"]["selected"] == case.route
                and dec["aisle"]["selection"]["candidates"][case.route]["feasible"],
                "Infeasible or mismatched route",
            )
            dispatch = read(path / "dispatch.json")
            requested = [
                r["activity"]["description"]["one_of"][0]["waypoint"]
                for r in read(path / "task-request.json")["request"]["description"]["phases"]
            ]
            reached = []
            for event in dispatch["callbacks"]:
                if event["event"] == "reached" and (not reached or reached[-1] != event["xy"]):
                    reached.append(event["xy"])
            require(
                requested == cfg["routes"][case.route][1:] + ["arrival"]
                and reached == [cfg["nodes"][n] for n in requested]
                and dispatch["response"]["success"],
                "RMF plan and driven route differ",
            )
            plan = read(path / "bay-plan.json")
            mid = [y for x, y in plan["path"] if 14 < x < 15]
            require(
                mid
                and min(y * (1 if case.side == "left" else -1) for y in mid) > 0.5
                and plan["occupied_preserved"]
                and plan["geometric_map_restored"],
                "Nav2 physical path or occupancy mismatch",
            )
            if version == "geometric":
                require(
                    plan["changed_free_cells"] == 0 and all(d["mode"] == "local" for d in dec.values()),
                    "Geometric control",
                )
            for d in dec.values():
                if d["mode"] == "served":
                    require(
                        d["identity"] == identities[version]
                        and d["applied_age_sim_s"] <= 1.5
                        and d["latency_ms"] <= 1000,
                        "Invalid advice applied",
                    )
            energy = table(path / "energy.csv")
            rows.append(
                dict(
                    index=index,
                    version=version,
                    traffic=spec["traffic"]["id"],
                    regime=spec["traffic"]["regime"],
                    bay=spec["bay"]["id"],
                    slow_side=spec["slow_side"],
                    route=case.route,
                    side=case.side,
                    minimum_soc=float(min(energy["soc_fraction"])),
                    pallet_clearance_m=actual["pallet_clearance_m"],
                    bay_s=actual["bay_s"],
                    delivery_s=actual["delivery_s"],
                    modeled_wh=actual["modeled_wh"],
                    wait_s=actual["wait_s"],
                    modes={k: d["mode"] for k, d in dec.items()},
                    predictions={k: d.get("predictions") for k, d in dec.items()},
                    rmf_task=dispatch["response"]["state"]["booking"]["id"],
                    nav2_points=len(plan["path"]),
                    changed_free_cells=plan["changed_free_cells"],
                    side_forecast_winner=(
                        min(dec["bay"]["predictions"], key=lambda s: dec["bay"]["predictions"][s]["seconds"])
                        if "predictions" in dec["bay"]
                        else None
                    ),
                    hashes={
                        n: sha(path / n)
                        for n in (
                            "frozen-groups.json",
                            "effective-fixture.json",
                            "dispatch.json",
                            "decisions.json",
                            "bay-plan.json",
                            "pose.csv",
                            "energy.csv",
                            "captures.json",
                        )
                    },
                )
            )
        require(len(fixtures) == 1, "Paired controllers drove different fixtures")
    return rows


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("raw", "identities", "output"):
        p.add_argument(n, type=Path)
    a = p.parse_args()
    write_json(a.output, audit(a.raw, read(a.identities)))

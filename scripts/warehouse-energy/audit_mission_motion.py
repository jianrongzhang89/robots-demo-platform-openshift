"""Rebuild the closed-loop qualification from transferred logs, plans, pixels and physical traces."""
import argparse
from pathlib import Path

import numpy as np
from mission_audit import audit_trial, read, require, sha, table
from mission_scene import Mission, write_json
from run_mission_motion import SCENARIOS


def summarize(raw, output, parity):
    proof = read(parity)
    require(
        proof["requests"] == 72
        and proof["max_difference_s"] <= 0.001
        and proof["p95_ms"] <= 250
        and proof["max_ms"] <= 1000,
        "Serving parity or latency",
    )
    summary = {}
    identity = proof["identity"]
    for scenario, (regime, slow, mode) in SCENARIOS.items():
        runs = [p for p in raw.glob(scenario + "-[0-9][0-9]") if (p / "outcome.json").is_file()]
        require(len(runs) == 1, "Expected one qualified outcome for " + scenario)
        p = runs[0]
        cfg = read(p / "effective-fixture.json")
        design = read(p / "design.json")
        case = Mission(scenario, design["route"], design["side"], "busy", slow)
        actual = audit_trial(p, cfg, case, design["seed"])
        original = read(p / "outcome.json")
        require(
            all(
                abs(actual[k] - original[k]) < 1e-6
                for k in ("modeled_wh", "bay_s", "wait_s", "pallet_clearance_m")
            ),
            "Outcome readback",
        )
        plan = read(p / "bay-plan.json")
        dispatch = read(p / "dispatch.json")
        decisions = read(p / "decisions.json")
        req = read(p / "task-request.json")
        seq = [
            a["activity"]["description"]["one_of"][0]["waypoint"]
            for a in req["request"]["description"]["phases"]
        ]
        reached = []
        for e in dispatch["callbacks"]:
            if e["event"] == "reached" and (not reached or reached[-1] != e["xy"]):
                reached.append(e["xy"])
        require(
            seq == cfg["routes"][case.route][1:] + ["arrival"]
            and reached == [cfg["nodes"][n] for n in seq]
            and dispatch["response"]["success"],
            "RMF dispatch-to-motion chain",
        )
        chosen = decisions["aisle"]["selection"]
        require(
            chosen["selected"] == case.route and chosen["candidates"][case.route]["feasible"],
            "Dispatch mismatch",
        )
        path = np.array(plan["path"])
        middle = path[(path[:, 0] > 14) & (path[:, 0] < 15), 1]
        require(
            len(middle) > 0 and np.all(middle * (1 if case.side == "left" else -1) > 0.5),
            "Planner-to-wheel side mismatch",
        )
        require(plan["occupied_preserved"] and plan["geometric_map_restored"], "Map integrity")
        result_mode = (
            "served" if mode == "served" else "scripted" if mode.startswith("script-") else "fallback"
        )
        require(
            all(row["mode"] == result_mode for row in decisions.values()), "Unexpected source in " + scenario
        )
        for row in decisions.values():
            if result_mode == "served":
                require(
                    row["identity"] == identity
                    and row["latency_ms"] <= row["deadline_ms"]
                    and row["applied_age_sim_s"] <= 1.5,
                    "Expired or wrong identity",
                )
            if result_mode == "fallback":
                require(row["reason"] and "predictions" not in row, "Missing fallback reason")
        if result_mode in ("served", "scripted"):
            expected_side = min(
                decisions["bay"]["predictions"], key=lambda s: decisions["bay"]["predictions"][s]["seconds"]
            )
            require(
                case.side == expected_side and plan["changed_free_cells"] > 0 and plan["expiry_observed"],
                "Advice did not drive planned side",
            )
        else:
            require(
                plan["changed_free_cells"] == 0 and plan["advisory_cost_occupancy"] == 0,
                "Fallback changed geometry",
            )
        energy = table(p / "energy.csv")
        require(
            actual["delivery_s"] <= 900 and min(energy["soc_fraction"]) >= 0.20, "Mission reserve or deadline"
        )
        summary[scenario] = dict(
            directory=p.name,
            regime=regime,
            slow_side=slow,
            source=result_mode,
            route=case.route,
            side=case.side,
            wait_s=actual["wait_s"],
            bay_s=actual["bay_s"],
            delivery_s=actual["delivery_s"],
            modeled_wh=actual["modeled_wh"],
            pallet_clearance_m=actual["pallet_clearance_m"],
            minimum_soc=float(min(energy["soc_fraction"])),
            rmf_task=dispatch["response"]["state"]["booking"]["id"],
            rmf_reached=seq,
            nav2_points=len(path),
            changed_free_cells=plan["changed_free_cells"],
            expiry_observed=plan["expiry_observed"],
            geometric_map_restored=plan["geometric_map_restored"],
            forecasts={k: row.get("predictions") for k, row in decisions.items()},
            fallback_reasons={k: row["reason"] for k, row in decisions.items() if "reason" in row},
            latency_ms={k: row["latency_ms"] for k, row in decisions.items() if "latency_ms" in row},
            evidence_sha256={
                name: sha(p / name)
                for name in (
                    "task-request.json",
                    "dispatch.json",
                    "decisions.json",
                    "bay-plan.json",
                    "events.json",
                    "pose.csv",
                    "energy.csv",
                    "captures.json",
                    "effective-fixture.json",
                )
            },
        )

    def action(name):
        return summary[name]["route"], summary[name]["side"]

    require(
        action("quiet-left") == ("direct", "right")
        and action("quiet-right") == ("direct", "left")
        and action("sustained-left") == ("bypass", "right"),
        "Live reversals",
    )
    require(
        action("script-direct-left") == ("direct", "left")
        and action("script-bypass-right") == ("bypass", "right"),
        "Scripted flips",
    )
    require(action("restored") == action("sustained-left"), "Restored v1 decisions")
    for scenario in ("stale", "timeout", "unavailable", "wrong-version", "restored"):
        require(
            summary[scenario]["evidence_sha256"]["effective-fixture.json"]
            == summary["sustained-left"]["evidence_sha256"]["effective-fixture.json"],
            "Unmatched fault control",
        )
    require(
        summary["unavailable-right"]["evidence_sha256"]["effective-fixture.json"]
        == summary["quiet-right"]["evidence_sha256"]["effective-fixture.json"],
        "Unmatched right-side outage",
    )
    write_json(output, dict(model=identity, qualified=len(summary), scenarios=summary))


def plot_paths(raw, summary_file, image):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle

    scenarios = read(summary_file)["scenarios"]
    fig, (aisles, bay) = plt.subplots(
        1, 2, figsize=(11, 3.9), gridspec_kw={"width_ratios": [1.65, 1]}, layout="constrained"
    )
    colors = {"quiet-left": "#126848", "sustained-left": "#565099", "quiet-right": "#bc591c"}
    for name, ax, label in (
        ("sustained-left", aisles, "Sustained traffic"),
        ("quiet-left", aisles, "Quiet traffic"),
        ("quiet-left", bay, "Slow zone on left"),
        ("quiet-right", bay, "Slow zone on right"),
    ):
        pose = table(raw / scenarios[name]["directory"] / "pose.csv")
        ax.plot(pose["x"], pose["y"], color=colors[name], lw=2.5, label=label)
    cfg = read(raw / scenarios["quiet-left"]["directory"] / "effective-fixture.json")
    for ax in (aisles, bay):
        (x, y), (w, h, _) = cfg["pallet"]["center"], cfg["pallet"]["size"]
        ax.add_patch(Rectangle((x - w / 2, y - h / 2), w, h, color="#785a42"))
        ax.set_aspect("equal")
        ax.set_xlabel("Warehouse x (m)")
        ax.grid(alpha=0.16)
        ax.set_axisbelow(True)
        ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.4), frameon=False, ncol=2, fontsize=9)
    aisles.set_title("Aisle driven at dispatch", loc="left")
    aisles.set_ylabel("Warehouse y (m)")
    aisles.set(xlim=(-0.3, 16.8), ylim=(-1.15, 2.65), yticks=[-1, 0, 1, 2])
    for cx in cfg["crossings_x_m"]:
        aisles.plot(cx, 0, marker="|", color="#202020", ms=11)
    bay.set_title("Path driven around the pallet", loc="left")
    bay.set(xlim=(12.55, 16.5), ylim=(-1.23, 1.23))
    fig.savefig(image, dpi=160, bbox_inches="tight")
    plt.close(fig)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("raw", "parity", "output"):
        p.add_argument(n, type=Path)
    p.add_argument("--plot", type=Path)
    a = p.parse_args()
    summarize(a.raw, a.output, a.parity)
    if a.plot:
        plot_paths(a.raw, a.output, a.plot)

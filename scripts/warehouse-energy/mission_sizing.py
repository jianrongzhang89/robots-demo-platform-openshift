"""Pilot statistics and the pre-training allocation of independent simulation groups."""
from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path
from statistics import correlation, mean, median, stdev

from mission_audit import require, sha
from mission_pilot import REGIMES, conditions
from mission_scene import FIXTURE


def group_signature(overrides):
    physical = {k: v for k, v in overrides.items() if k not in ("regime", "payload_kg")}
    return hashlib.sha256(json.dumps(physical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def validate_splits(blocks):
    seen_ids, seen_conditions = set(), set()
    for block, groups in blocks.items():
        for g in groups:
            require(g["id"] not in seen_ids and g["signature"] not in seen_conditions,
                    "Schedule or bay layout reused in split " + block)
            seen_ids.add(g["id"])
            seen_conditions.add(g["signature"])


def evaluation_n(sd, half_width, minimum, multiple):
    return multiple*math.ceil(max(minimum, (1.96*sd/half_width)**2)/multiple)


def make_splits(pilot, route_sd, old_route_sd, bay_sd):
    # Pilot variation of the forced alternatives is a planning proxy for the future policy contrast.
    # Keep enough independent groups to cover the traffic and payload strata even with a small pilot SD.
    later_r = evaluation_n(route_sd, .0125, 24, 3)
    later_b = evaluation_n(bay_sd, 2.5, 12, 2)
    old_r = evaluation_n(old_route_sd, .010, 24, 6)
    old_b = evaluation_n(bay_sd, 2., 12, 2)
    design = [
        ("early_train", (15, 10, 5), 16), ("early_validation", (6, 4, 2), 8),
        ("early_calibration", (12, 8, 4), 24), ("adapt_train", (5, 10, 15), 16),
        ("adapt_validation", (2, 4, 6), 8), ("adapt_calibration", (4, 8, 12), 24),
        ("early_regression", (old_r//2, old_r//3, old_r//6), old_b),
        ("later_test", (later_r//3,)*3, later_b)]
    blocks = {"pilot_design_only": list(pilot.values())}
    seed = 1000000
    for block, counts, layouts in design:
        groups = []
        for task, regime, count in [("aisle", r, n) for r, n in zip(REGIMES, counts)]+[("bay", None, layouts)]:
            for i in range(count):
                seed += 1
                cfg = conditions(seed, task, regime)
                groups.append(dict(task=task, regime=regime, seed=seed,
                                   payloads_kg=[0., .5] if task == "aisle" else [.5*(i%2)],
                                   id=("traffic-" if task == "aisle" else "scene-")+str(seed),
                                   signature=group_signature(cfg)))
        blocks[block] = groups
    validate_splits(blocks)
    return blocks


def local_rule(aisles, missions):
    """Score a simple median queue-clearance forecast with one complete traffic schedule held out."""
    snapshots = {m["job"]["pair"]: m["inputs"]["telemetry"]["crossings"] for m in missions
                 if m["job"]["task"] == "aisle" and m["result"]["route"] == "direct"}
    states = {pair: tuple(c["occupied"] for c in crossings) for pair, crossings in snapshots.items()}
    predictions, errors, regrets = [], [], []
    for held in aisles:
        train = [r for r in aisles if r["group"] != held["group"] and r["payload_kg"] == held["payload_kg"]]
        neighbors = [r for r in train if states[r["pair"]] == states[held["pair"]]]
        wait = median(r["direct_wait_s"] for r in neighbors or train)
        clear_wh = mean(r["modeled_wh"]["direct"] for r in train if r["regime"] == "quiet")
        bypass_wh = mean(r["modeled_wh"]["bypass"] for r in train)
        idle = median(r["observed_idle_w"] for r in train if r["observed_idle_w"] is not None)
        picked = "direct" if clear_wh+idle*wait/3600 <= bypass_wh else "bypass"
        predictions.append(wait)
        regrets.append(held["modeled_wh"][picked]-min(held["modeled_wh"].values()))
        errors.append(abs(wait-held["direct_wait_s"]))
    fixed = {route:dict(correct_choices=sum(r["modeled_wh"][route] == min(r["modeled_wh"].values()) for r in aisles),
                        mean_excess_wh=mean(r["modeled_wh"][route]-min(r["modeled_wh"].values()) for r in aisles))
             for route in ("direct", "bypass")}
    return dict(mean_excess_wh=mean(regrets), mean_absolute_wait_error_s=mean(errors),
                correct_choices=sum(r < 1e-10 for r in regrets), pairs=len(regrets),
                held_out_median_wait_range_s=[min(predictions), max(predictions)], always_choose=fixed,
                distinct_dispatch_occupancy_states=len(set(states.values())))


def design_next_collection(contrasts, attempts, missions):
    groups = {}
    for m in missions:
        j = m["job"]
        groups[j["group"]] = dict(id=j["group"], task=j["task"], seed=j["seed"],
                                  regime=j["regime"] if j["task"] == "aisle" else None,
                                  signature=group_signature(j["overrides"]))
    aisles = [r for r in contrasts if r["task"] == "aisle"]
    bays = [r for r in contrasts if r["task"] == "bay"]
    regimes = {}
    for regime in REGIMES:
        rows = [r for r in aisles if r["regime"] == regime]
        by_schedule = defaultdict(list)
        for r in rows:
            by_schedule[r["group"]].append(r["direct_minus_bypass_wh"])
        require(len(by_schedule) == 5 and all(len(v) == 2 for v in by_schedule.values()), "Incomplete route pilot")
        sd = stdev(mean(v) for v in by_schedule.values())
        regimes[regime] = dict(pairs=len(rows), mean_direct_wait_s=mean(r["direct_wait_s"] for r in rows),
                               direct_wins=sum(r["direct_minus_bypass_wh"] < 0 for r in rows),
                               mean_direct_minus_bypass_wh=mean(r["direct_minus_bypass_wh"] for r in rows),
                               schedule_sd_wh=sd)
    route_sd = math.sqrt(mean(r["schedule_sd_wh"]**2 for r in regimes.values()))
    early_sd = math.sqrt(sum(weight*regimes[r]["schedule_sd_wh"]**2
                             for weight, r in zip((.5, 1/3, 1/6), REGIMES)))
    bay_contrasts = defaultdict(list)
    for r in bays:
        if r["regime"] != "clear":
            sign = 1 if r["regime"] == "left" else -1
            bay_contrasts[r["group"]].append(sign*r["left_minus_right_s"])
    require(len(bay_contrasts) == 5 and all(len(v) == 2 for v in bay_contrasts.values()), "Incomplete bay pilot")
    penalties = [mean(v) for v in bay_contrasts.values()]
    bay_sd = stdev(penalties)
    blocks = make_splits(groups, route_sd, early_sd, bay_sd)
    costs = {}
    for task in ("aisle", "bay"):
        names = {m["job"]["case"]["name"] for m in missions if m["job"]["task"] == task}
        records = [r for r in attempts if r["mission"] in names]
        costs[task] = dict(accepted=len(names), attempts=len(records), raw_bytes=sum(r.get("bytes", 0) for r in records),
                           observed_worker_s=sum(r.get("wall_s", 0.) for r in records))
    budgets = {}
    for block, allocation in blocks.items():
        if block == "pilot_design_only":
            continue
        counts = Counter(g["task"] for g in allocation)
        runs = dict(aisle=4*counts["aisle"], bay=6*counts["bay"])
        budgets[block] = dict(groups=dict(counts), forced_traversals=runs,
                              worker_hours=sum(n*costs[t]["observed_worker_s"]/costs[t]["accepted"]
                                               for t, n in runs.items())/3600,
                              raw_gib=sum(n*costs[t]["raw_bytes"]/costs[t]["accepted"]
                                          for t, n in runs.items())/(1024**3))
    total_time = max(r["started_unix"]+r.get("wall_s", 0) for r in attempts)-min(r["started_unix"] for r in attempts)
    clear_routes = {}
    for payload in (0., .5):
        quiet = [r for r in aisles if r["regime"] == "quiet" and r["payload_kg"] == payload]
        clear = {route: mean(r["modeled_wh"][route] for r in quiet) for route in ("direct", "bypass")}
        idle = median(r["observed_idle_w"] for r in aisles if r["payload_kg"] == payload and r["observed_idle_w"] is not None)
        clear_routes[str(payload)] = dict(modeled_wh=clear, observed_idle_w=idle,
                                          approximate_crossover_s=3600*(clear["bypass"]-clear["direct"])/idle)
    summary = dict(regimes=regimes, independent_layouts=len(penalties), bay_penalty_mean_s=mean(penalties),
                   bay_penalty_layout_sd_s=bay_sd, route_within_regime_schedule_sd_wh=route_sd,
                   costs=costs, acquisition_elapsed_s=total_time, budgets=budgets,
                   queue_baseline=local_rule(aisles, missions), clear_routes_by_payload=clear_routes,
                   examples={"direct_wait_s":len(aisles), "extra_bay_s":2*len(bays)},
                   within_layout_switches=sum(all(x > 0 for x in vals) for vals in bay_contrasts.values()))
    by_schedule = defaultdict(list)
    for pair in aisles:
        by_schedule[pair["group"]].append(pair)
    widths = [mean(p["visible_cart_width_px"] for p in paired) for paired in by_schedule.values()]
    waits = [mean(p["direct_wait_s"] for p in paired) for paired in by_schedule.values()]
    summary["camera_check"] = dict(schedules=len(waits), min_cart_width_px=min(widths),
                                   max_cart_width_px=max(widths), width_wait_pearson_r=correlation(widths, waits))
    gates = dict(minimum_v2_gain={"mean_route_regret_wh":.025, "mean_bay_time_s":5.},
                 maximum_early_regression={"mean_route_regret_wh":.010, "mean_bay_time_s":2.},
                 later_confidence=.95, interval_unit={"aisle":"schedule","bay":"layout"},
                 maximum_reserve_clearance_or_collision_violations=0,
                 shortest_route_comparison={"minimum_mean_wh_reduction_fraction":.05,
                                            "maximum_mean_time_increase_fraction":.10})
    return summary, dict(version=1, fixture_sha256=sha(FIXTURE),
                         condition_generator_sha256=sha(Path(__file__).with_name("mission_pilot.py")),
                         blocks=blocks, release_gates=gates)

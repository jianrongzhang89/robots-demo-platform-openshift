"""Account for completed and interrupted recordings and check the available physical traces."""
import argparse
from collections import Counter
from pathlib import Path

import numpy as np

from mission_audit import pallet_distance, read, require, sha, table
from mission_scene import write_json


def audit(raw, dataset):
    from collections import defaultdict

    total = Counter()
    failures = []
    first_start = float("inf")
    last_finish = 0.0
    minimum_soc = 1.0
    minimum_clearance = float("inf")
    online = defaultdict(Counter)
    for shard in sorted(raw.glob("shard-*")):
        if not shard.is_dir():
            continue
        for f in sorted(shard.glob("*.receipt.json")):
            receipt = read(f)
            first_start = min(first_start, receipt["started_unix"])
            last_finish = max(last_finish, receipt["started_unix"] + receipt["wall_s"])
            status = receipt["status"]
            total[status] += 1
            run = shard / receipt["directory"]
            if status == "accepted":
                row = read(run / "examples.json")["outcomes"]
                minimum_clearance = min(minimum_clearance, row["pallet_clearance_m"])
                run_soc = float(np.min(table(run / "energy.csv")["soc_fraction"]))
                minimum_soc = min(minimum_soc, run_soc)
                total["deadline_misses"] += int(row["delivery_s"] > 900)
                total["observed_safety_violations"] += int(row["pallet_clearance_m"] <= 0 or run_soc < 0.2)
                if (run / "model-decision.json").exists():
                    record = read(run / "model-decision.json")
                    online[record["role"]][record["executed"]] += 1
                continue
            log = run.with_suffix(".log")
            lines = log.read_text(errors="replace").strip().splitlines()
            detail = dict(
                directory=str(run.relative_to(raw)),
                reason=lines[-1] if lines else "no diagnostic",
                log_sha256=sha(log),
            )
            try:
                cfg = read(run / "effective-fixture.json")
                poses = table(run / "pose.csv")
                t, x, y = poses["t"], poses["x"], poses["y"]
                energy = table(run / "energy.csv")
                min_soc = float(np.min(energy["soc_fraction"]))
                clearance = (
                    min(pallet_distance(cfg, a, b) for a, b in zip(x, y)) - cfg["robot_envelope_radius_m"]
                )
                min_cart_clear = True
                for i, cx in enumerate(cfg["crossings_x_m"]):
                    cart = table(run / f"cart-{i}.csv")
                    mask = (t >= cart["t"][0]) & (t <= cart["t"][-1])
                    require(mask.any(), "No synchronized cart samples")
                    cart_y = np.interp(t[mask], cart["t"], cart["y"])
                    min_cart_clear &= not np.any((abs(cart_y - y[mask]) < 0.55) & (abs(x[mask] - cx) < 0.49))
                minimum_soc = min(minimum_soc, min_soc)
                minimum_clearance = min(minimum_clearance, clearance)
                violations = int(clearance <= 0 or min_soc < 0.20 or not min_cart_clear)
                total["observed_safety_violations"] += violations
                total["deadline_misses"] += int(t[-1] - cfg["dispatch_s"] > 900)
                detail.update(
                    sampled_until_sim_s=float(t[-1]),
                    minimum_soc=min_soc,
                    pallet_clearance_m=clearance,
                    cart_footprints_clear=bool(min_cart_clear),
                    observed_safety_violation=bool(violations),
                )
            except (ValueError, OSError, KeyError, IndexError) as exc:
                total["incomplete_safety_traces"] += 1
                detail["trace_limitation"] = str(exc)
            failures.append(detail)
    require(
        total["accepted"] == dataset["accepted"] and len(failures) + total["accepted"] == dataset["attempts"],
        "Attempt totals differ",
    )
    return dict(
        accepted=total["accepted"],
        failed=len(failures),
        attempts=dataset["attempts"],
        deadline_misses=total["deadline_misses"],
        minimum_soc=minimum_soc,
        minimum_pallet_clearance_m=minimum_clearance,
        observed_safety_violations=total["observed_safety_violations"],
        first_start_unix=first_start,
        last_finish_unix=last_finish,
        incomplete_safety_traces=total["incomplete_safety_traces"],
        online_actions=online,
        failures=failures,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("raw", "dataset", "output"):
        p.add_argument(n, type=Path)
    a = p.parse_args()
    write_json(a.output, audit(a.raw, read(a.dataset)))

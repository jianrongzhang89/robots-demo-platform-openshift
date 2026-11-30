"""Join actual geometric Nav2 plans to the same measured alternatives as the frozen models."""
import argparse
import json
from pathlib import Path
from statistics import mean
from score_adaptation import contrast


def compare(directory, pairs, seed):
    paths = {}
    for file in sorted(directory.glob("shard-*.json")):
        for plan in json.loads(file.read_text()):
            key = (plan["block"], plan["pair"])
            if key in paths:
                raise ValueError("Duplicate geometric plan")
            paths[key] = plan
    rows = []
    for line in pairs.read_text().splitlines():
        r = json.loads(line)
        if r["task"] != "bay":
            continue
        plan = paths.pop((r["block"], r["pair"]))
        if r["group"] != plan["group"]:
            raise ValueError("Nav2 plan and recorded pair disagree")
        side = plan["side"]
        r["policies"]["geometric_nav2"] = dict(action=side, cost=r["actual_costs"][side])
        rows.append(r)
    if paths:
        raise ValueError("Unmatched geometric plans")
    result = {}
    for block in sorted({r["block"] for r in rows}):
        part = [r for r in rows if r["block"] == block]
        marked = [r for r in part if r["regime"] != "clear"]
        result[block] = dict(
            all_plans=len(part),
            marked_pairs=len(marked),
            left_selections=sum(r["policies"]["geometric_nav2"]["action"] == "left" for r in part),
            mean_marked_time_s=mean(r["policies"]["geometric_nav2"]["cost"] for r in marked),
            versus_v2=contrast(marked, "bay", "geometric_nav2", "v2", seed),
        )
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("directory", "pairs", "output"):
        p.add_argument(name, type=Path)
    a = p.parse_args()
    cfg = json.loads(
        (
            Path(__file__).resolve().parents[2] / "config/warehouse-energy/mission-adaptation-v2.json"
        ).read_text()
    )
    a.output.write_text(
        json.dumps(compare(a.directory, a.pairs, cfg["seed"]), indent=2, allow_nan=False) + "\n"
    )

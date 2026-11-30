"""Exercise the private endpoint from a robot pod using every early-validation recording."""
import argparse
import json
from pathlib import Path
from statistics import median
import zipfile
from mission_client import Client


def qualify(bundle, policy, reference):
    expected = {(t, r["pair"], r["candidate"]): r for t, rows in reference.items() for r in rows}
    client = Client(policy["identity"])
    results = []
    with zipfile.ZipFile(bundle) as z:
        for line in z.read("examples.jsonl").splitlines():
            r = json.loads(line)
            task = r["metadata"]["task"]
            obs = r["inputs"]
            if task == "bay":
                wp = obs.pop("candidate_waypoints_xy_m")
                side = "left" if wp[0][1] > 0 else "right"
                candidates = {
                    k: dict(
                        candidate_waypoints_xy_m=[[x, abs(y) * (1 if k == "left" else -1)] for x, y in wp]
                    )
                    for k in ("left", "right")
                }
            else:
                side = "direct"
                candidates = {"direct": {}}
            row = client.predict(task, obs, candidates, z.read)
            if row["mode"] != "served":
                raise RuntimeError(row)
            error = abs(
                row["predictions"][side]["seconds"]
                - expected.pop((task, r["metadata"]["pair"], side))["predicted_s"]
            )
            results.append(
                dict(
                    task=task,
                    pair=r["metadata"]["pair"],
                    side=side,
                    latency_ms=row["latency_ms"],
                    difference_s=error,
                )
            )
    if expected or max(r["difference_s"] for r in results) > 0.001:
        raise ValueError("Endpoint parity failed")
    times = sorted(r["latency_ms"] for r in results)
    return dict(
        requests=len(results),
        identity=policy["identity"],
        median_ms=median(times),
        p95_ms=times[(95 * len(times) + 99) // 100 - 1],
        max_ms=max(times),
        max_difference_s=max(r["difference_s"] for r in results),
        rows=results,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    for n in ("bundle", "policy", "reference", "output"):
        p.add_argument(n, type=Path)
    a = p.parse_args()
    a.output.write_text(
        json.dumps(
            qualify(a.bundle, json.loads(a.policy.read_text()), json.loads(a.reference.read_text())), indent=2
        )
        + "\n"
    )

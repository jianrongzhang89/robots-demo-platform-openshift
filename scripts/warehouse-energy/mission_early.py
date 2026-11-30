"""Collect only the three frozen v1 blocks. An entire group stays on one worker."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
from pathlib import Path
import sys

from mission_audit import read, require, sha
from mission_pilot import acquire, atomic_json, conditions, run_job
from mission_scene import FIXTURE, Mission, ROOT
from mission_sizing import group_signature, validate_splits
from run_mission_learning import compile_cart


SPLIT = ROOT/"docs/validation/warehouse-energy/mission-learning/pilot/split-manifest.json"
EARLY = ("early_train", "early_validation", "early_calibration")


def assigned(manifest, shard, count, blocks=EARLY):
    validate_splits(manifest["blocks"])
    require(manifest["fixture_sha256"] == sha(FIXTURE), "Frozen fixture changed")
    jobs = []
    index = 0
    for block in blocks:
        for group in manifest["blocks"][block]:
            selected = index % count == shard
            index += 1
            if not selected:
                continue
            seed, task, regime = group["seed"], group["task"], group["regime"]
            overrides = conditions(seed, task, regime)
            require(group_signature(overrides) == group["signature"], "Frozen physical conditions changed")
            for payload in group["payloads_kg"]:
                for zone in (["clear"] if task == "aisle" else ["clear","left","right"]):
                    group_id = group["id"]
                    pair = f"{group_id}-p{int(payload*2)}-{zone}"
                    actions = ["direct","bypass"] if task == "aisle" else ["left","right"]
                    if (seed+int(payload*2)+(zone=="right")) % 2:
                        actions.reverse()
                    for action in actions:
                        name = f"{pair}-{action}"
                        case = (Mission(name, action, "left", "busy", zone) if task == "aisle"
                                else Mission(name, "bay_reset", action, "clear", zone))
                        jobs.append(dict(task=task, block=block, group=group_id, pair=pair, seed=seed,
                                         regime=regime if task == "aisle" else zone, case=case._asdict(),
                                         overrides=dict(overrides, payload_kg=payload)))
    return jobs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--shard", type=int, required=True)
    parser.add_argument("--workers", type=int, required=True)
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--rtf", type=float, default=5.)
    parser.add_argument("--attempt", help=argparse.SUPPRESS)
    parser.add_argument("--mission", help=argparse.SUPPRESS)
    args = parser.parse_args()
    require(0 <= args.shard < args.workers and args.jobs > 0 and args.rtf > 0, "Invalid worker settings")
    args.output = args.output.resolve()
    jobs = assigned(read(SPLIT), args.shard, args.workers)
    planfile = args.output/"plan.json"
    if args.attempt:
        job = next(j for j in jobs if j["case"]["name"] == args.mission)
        acquire(args, job, args.output/args.attempt)
        return
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output/".collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        code = ("mission_early.py", "mission_pilot.py", "mission_scene.py", "mission_trial.py", "mission_audit.py",
                "run_mission_learning.py", "MissionCart.cc", "build_navigation.py", "build_fixture.py")
        plan = dict(shard=args.shard, workers=args.workers, split_sha256=sha(SPLIT), fixture_sha256=sha(FIXTURE),
                    code_sha256={n:sha(Path(__file__).with_name(n)) for n in code}, rtf=args.rtf, jobs=jobs)
        require(not planfile.exists() or read(planfile) == plan, "Acquisition plan changed on resume")
        atomic_json(planfile, plan)
        compile_cart(args.output)
        worker = [sys.executable, str(Path(__file__).resolve()), "--output", str(args.output), "--shard", str(args.shard),
                  "--workers", str(args.workers), "--rtf", str(args.rtf)]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            ok = list(pool.map(lambda j: run_job(args, j, worker), jobs))
        if not all(ok):
            raise SystemExit("Incomplete shard. Failed attempts and logs have been retained.")


if __name__ == "__main__":
    main()

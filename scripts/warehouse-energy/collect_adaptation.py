"""Collect frozen adaptation or evaluation blocks. V1 drives the first arm of each training pair."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import fcntl
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from mission_audit import artifact_hashes, audit_trial, read, require, sha
from mission_client import Client, select_aisle
from mission_early import SPLIT, assigned
from mission_pilot import acquire, atomic_json, run_job
from mission_scene import FIXTURE, Mission
from run_mission_learning import compile_cart, trial
from run_mission_motion import POLICY, live_observation

SERIES = {
    "adaptation": ("adapt_train", "adapt_validation", "adapt_calibration"),
    "evaluation": ("later_test", "early_regression"),
}


class Decision:
    def __init__(self, jobs, forced):
        self.jobs, self.forced = jobs, forced
        self.executed_case = None
        self.policy = read(POLICY)
        self.client = Client(self.policy["identity"])

    def __call__(self, task, recorder, cutoff, cfg):
        decision = "dispatch" if task == "aisle" else "bay_entry"
        observation = live_observation(recorder, decision, cutoff, cfg)
        candidates = (
            {"direct": {}}
            if task == "aisle"
            else {
                s: {"candidate_waypoints_xy_m": [cfg["nodes"][s + "_in"], cfg["nodes"][s + "_out"]]}
                for s in ("left", "right")
            }
        )
        result = self.client.predict(
            task, observation, candidates, lambda name: (recorder.directory / name).read_bytes()
        )
        require(result["mode"] == "served", "Unqualified model response: " + str(result.get("reason")))
        if task == "aisle":
            choice = select_aisle(self.policy, observation["telemetry"], result)["selected"]
        else:
            choice = min(candidates, key=lambda s: result["predictions"][s]["seconds"])
        require(choice is not None, "Model action deferred")
        key = "route" if task == "aisle" else "side"
        job = next(
            j
            for j in self.jobs
            if (j["case"]["name"] == self.forced if self.forced else j["case"][key] == choice)
        )
        self.executed_case = Mission(**job["case"])
        with recorder.lock:
            age = recorder.poses[-1]["t"] - cutoff
        require(age <= 1.5, "Expired model response")
        atomic_json(
            recorder.directory / "model-decision.json",
            dict(
                **result,
                chosen=choice,
                executed=job["case"][key],
                group=job["group"],
                pair=job["pair"],
                applied_age_sim_s=age,
                role="matched_alternative" if self.forced else "v1_policy",
            ),
        )
        return job["case"][key]


def policy_pair(args, command, jobs):
    pair = jobs[0]["pair"]
    remaining = {j["case"]["name"] for j in jobs}
    for arm in ("policy", "alternative"):
        previous = sorted(args.output.glob(f"{pair}-{arm}-try*.receipt.json"))
        good = [read(p) for p in previous if read(p)["status"] == "accepted"]
        if good:
            (r,) = good
            run = args.output / r["directory"]
            require(
                sha(run / "artifacts-sha256.json") == r["raw_sha256"]
                and artifact_hashes(run) == read(run / "artifacts-sha256.json"),
                "Cannot resume changed recording",
            )
            remaining.remove(r["mission"])
            continue
        forced = next(iter(remaining)) if arm == "alternative" else ""
        for i in range(len(previous) + 1, len(previous) + 4):
            name = f"{pair}-{arm}-try{i:03d}"
            out = args.output / name
            receipt = out.with_suffix(".receipt.json")
            record = dict(
                mission=forced or jobs[0]["case"]["name"],
                directory=name,
                status="started",
                role=arm,
                started_unix=time.time(),
            )
            atomic_json(receipt, record)
            env = dict(
                os.environ,
                GZ_PARTITION="adapt_" + uuid.uuid4().hex,
                OPENBLAS_NUM_THREADS="1",
                OMP_NUM_THREADS="1",
            )
            with out.with_suffix(".log").open("w") as f:
                rc = subprocess.run(
                    [*command, "--attempt", name, "--pair", pair, "--forced", forced],
                    env=env,
                    stdout=f,
                    stderr=subprocess.STDOUT,
                ).returncode
            record.update(
                returncode=rc,
                wall_s=time.time() - record["started_unix"],
                status="failed",
                bytes=sum(p.stat().st_size for p in out.glob("*") if p.is_file()),
            )
            if rc == 0:
                mission = read(out / "design.json")["mission"]
                remaining.remove(mission)
                record.update(
                    mission=mission, status="accepted", raw_sha256=sha(out / "artifacts-sha256.json")
                )
            atomic_json(receipt, record)
            print(name, record["status"], flush=True)
            if rc == 0:
                break
        else:
            return False
    return True


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("series", choices=SERIES)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--shard", type=int, required=True)
    p.add_argument("--workers", type=int, required=True)
    p.add_argument("--jobs", type=int, default=2)
    p.add_argument("--rtf", type=float, default=6.0)
    for k in ("attempt", "mission", "pair", "forced"):
        p.add_argument("--" + k)
    a = p.parse_args()
    a.output = a.output.resolve()
    require(0 <= a.shard < a.workers and a.jobs > 0, "Invalid allocation")
    jobs = assigned(read(SPLIT), a.shard, a.workers, SERIES[a.series])
    pairs = defaultdict(list)
    for j in jobs:
        pairs[j["pair"]].append(j)
    if a.attempt:
        if a.pair:
            arms = pairs[a.pair]
            j = arms[0]
            decision = Decision(arms, a.forced)
            a.seed = j["seed"]
            cfg = read(FIXTURE) | j["overrides"]
            out = a.output / a.attempt
            trial(
                a,
                Mission(**j["case"]),
                cfg,
                out,
                dict(
                    group=j["group"],
                    pair=j["pair"],
                    task=j["task"],
                    collector_sha256=sha(Path(__file__).with_name("mission_pilot.py")),
                ),
                decision=decision,
            )
            audit_trial(out, cfg, decision.executed_case, a.seed)
        else:
            j = next(j for j in jobs if j["case"]["name"] == a.mission)
            acquire(a, j, a.output / a.attempt)
        return
    a.output.mkdir(parents=True, exist_ok=True)
    with (a.output / ".collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        files = (
            "collect_adaptation.py",
            "mission_early.py",
            "mission_pilot.py",
            "mission_scene.py",
            "mission_trial.py",
            "mission_audit.py",
            "run_mission_learning.py",
            "run_mission_motion.py",
            "mission_client.py",
            "MissionCart.cc",
            "build_navigation.py",
            "build_fixture.py",
        )
        plan = dict(
            shard=a.shard,
            workers=a.workers,
            series=a.series,
            split_sha256=sha(SPLIT),
            fixture_sha256=sha(FIXTURE),
            policy_sha256=sha(POLICY),
            code_sha256={n: sha(Path(__file__).with_name(n)) for n in files},
            rtf=a.rtf,
            jobs=jobs,
        )
        f = a.output / "plan.json"
        require(not f.exists() or read(f) == plan, "Acquisition plan changed")
        atomic_json(f, plan)
        compile_cart(a.output)
        cmd = [
            sys.executable,
            str(Path(__file__).resolve()),
            a.series,
            "--output",
            str(a.output),
            "--shard",
            str(a.shard),
            "--workers",
            str(a.workers),
            "--rtf",
            str(a.rtf),
        ]
        with ThreadPoolExecutor(max_workers=a.jobs) as pool:
            futures = []
            for arms in pairs.values():
                if arms[0]["block"] == "adapt_train":
                    futures.append(pool.submit(policy_pair, a, cmd, arms))
                else:
                    futures.extend(pool.submit(run_job, a, j, cmd) for j in arms)
            require(all(f.result() for f in futures), "Incomplete acquisition shard")


if __name__ == "__main__":
    main()

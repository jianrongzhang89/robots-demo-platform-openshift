"""Collect the balanced warehouse pilot, with immutable conditions and resumable attempts."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time
import uuid

from mission_scene import FIXTURE, Mission, write_json
from run_mission_learning import compile_cart, digest, trial


REGIMES = ("quiet", "intermittent", "sustained")
SHARDS = 5


def conditions(seed, task, regime=None):
    """A schedule fixes crossing traffic. A bay layout fixes all six matched passages."""
    rng = random.Random(seed)
    if task == "aisle":
        # The visible transfer size correlates with its service time. Timing includes independent jitter.
        bounds = {"quiet": (.28, .43, 14, 30), "intermittent": (.36, .59, 58, 101),
                  "sustained": (.52, .70, 113, 156)}
        lo, hi, start, stop = bounds[regime]
        size = rng.uniform(lo, hi)
        first = round(start + (stop-start)*(size-lo)/(hi-lo) + rng.uniform(-5, 5), 3)
        second = first + rng.choice([18., 59.]) + rng.uniform(-2, 2)
        if regime == "quiet":
            second = rng.uniform(32, 69)
        return dict(regime=regime, busy_release_after_dispatch_s=[first, round(second, 3)],
                    release_jitter_s=0, cart_lengths_m=[round(size, 4), round(rng.uniform(lo, hi), 4)])
    return dict(pallet={"center": [round(rng.uniform(14.40, 14.50), 4), 0],
                        "size": [round(rng.uniform(1.23, 1.45), 4), .54, .44]},
                marker_x_m=round(rng.uniform(13.92, 14.08), 4),
                slow_speed_mps=round(rng.uniform(.032, .044), 5))


def shard_plan(shard, first_seed=41000):
    if shard not in range(SHARDS):
        raise ValueError("shard must be 0 through 4")
    jobs = []
    for i, regime in enumerate(REGIMES):
        seed = first_seed + 10*shard+i
        group = f"traffic-{seed}"
        cfg = conditions(seed, "aisle", regime)
        for j, payload in enumerate((0., .5)):
            pair = f"{group}-p{j}"
            routes = ["direct", "bypass"]
            if (i+j+shard) % 2:
                routes.reverse()
            for route in routes:
                mission = Mission(f"{pair}-{route}", route, "left", "busy", "clear")
                jobs.append(dict(task="aisle", group=group, pair=pair, seed=seed, regime=regime,
                                 case=mission._asdict(), overrides=dict(cfg, payload_kg=payload)))
    seed = first_seed+10*shard+3
    group = f"scene-{seed}"
    cfg = conditions(seed, "bay")
    for i, zone in enumerate(("clear", "left", "right")):
        pair = f"{group}-{zone}"
        sides = ["left", "right"]
        if (shard+i) % 2:
            sides.reverse()
        for side in sides:
            mission = Mission(f"{pair}-{side}", "bay_reset", side, "clear", zone)
            jobs.append(dict(task="bay", group=group, pair=pair, seed=seed, regime=zone,
                             case=mission._asdict(), overrides=dict(cfg, payload_kg=.5*(shard%2))))
    return jobs


def atomic_json(path, data):
    temp = path.with_suffix(".tmp")
    write_json(temp, data)
    temp.replace(path)


def acquire(args, job, directory):
    cfg = json.loads(FIXTURE.read_text()) | job["overrides"]
    case = Mission(**job["case"])
    args.seed = job["seed"]
    trial(args, case, cfg, directory, metadata=dict(group=job["group"], pair=job["pair"],
                                                    task=job["task"], collector_sha256=digest(Path(__file__))))
    from mission_audit import audit_trial
    audit_trial(directory, cfg, case, args.seed)


def run_job(args, job, worker_command=None):
    from mission_audit import artifact_hashes, read
    name = job["case"]["name"]
    previous = sorted(args.output.glob(name + "-try*.receipt.json"))
    for path in previous:
        receipt = read(path)
        if receipt["status"] == "accepted":
            run = args.output/receipt["directory"]
            if digest(run/"artifacts-sha256.json") != receipt["raw_sha256"] or artifact_hashes(run) != read(run/"artifacts-sha256.json"):
                raise ValueError("Accepted artifacts changed in " + str(run))
            return True
    for number in range(len(previous)+1, len(previous)+3):
        directory = f"{name}-try{number:03d}"
        receipt_path = args.output/(directory+".receipt.json")
        receipt = dict(mission=name, directory=directory, status="started", started_unix=time.time())
        atomic_json(receipt_path, receipt)
        then = time.monotonic()
        env = dict(os.environ, GZ_PARTITION="pilot_"+uuid.uuid4().hex, GZ_IP="127.0.0.1",
                   OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1")
        with (args.output/(directory+".log")).open("w") as log:
            command = worker_command or [sys.executable, str(Path(__file__).resolve()), "--output", str(args.output),
                                         "--shard", str(args.shard), "--first-seed", str(args.first_seed),
                                         "--rtf", str(args.rtf)]
            child = subprocess.run([*command, "--attempt", directory, "--mission", name],
                                   env=env, stdout=log, stderr=subprocess.STDOUT)
        run = args.output/directory
        receipt.update(status="accepted" if child.returncode == 0 else "failed",
                       returncode=child.returncode, wall_s=time.monotonic()-then,
                       bytes=sum(p.stat().st_size for p in run.glob("*") if p.is_file()))
        if child.returncode == 0:
            receipt["raw_sha256"] = digest(run/"artifacts-sha256.json")
        atomic_json(receipt_path, receipt)
        print(directory, receipt["status"], flush=True)
        if child.returncode == 0:
            return True
    return False


def collect_main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--shard", required=True, type=int, choices=range(SHARDS))
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--first-seed", type=int, default=41000)
    parser.add_argument("--rtf", type=float, default=4.)
    parser.add_argument("--mission", help=argparse.SUPPRESS)
    parser.add_argument("--attempt", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    args.output = args.output.resolve()
    if args.jobs < 1 or args.rtf <= 0:
        parser.error("jobs and rtf must be positive")
    jobs = shard_plan(args.shard, args.first_seed)
    if args.attempt:
        job = next(j for j in jobs if j["case"]["name"] == args.mission)
        acquire(args, job, args.output/args.attempt)
        return
    args.output.mkdir(parents=True, exist_ok=True)
    with (args.output/".collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = dict(shard=args.shard, first_seed=args.first_seed, fixture_sha256=digest(FIXTURE), rtf=args.rtf,
                    code_sha256={n: digest(Path(__file__).with_name(n)) for n in
                                 ("mission_pilot.py", "mission_scene.py", "mission_trial.py", "mission_audit.py",
                                  "run_mission_learning.py", "MissionCart.cc", "build_navigation.py", "build_fixture.py")},
                    jobs=jobs)
        path = args.output/"plan.json"
        if path.exists() and json.loads(path.read_text()) != plan:
            raise ValueError("Cannot resume with different code or conditions")
        atomic_json(path, plan)
        compile_cart(args.output)
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            completed = list(pool.map(lambda job: run_job(args, job), jobs))
        if not all(completed):
            raise SystemExit("Some attempts failed. See the retained receipts and logs.")


if __name__ == "__main__":
    collect_main()

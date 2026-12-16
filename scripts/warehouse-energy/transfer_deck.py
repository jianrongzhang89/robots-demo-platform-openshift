"""Reproduce the paired Gazebo recordings and live RMF/Nav2 demonstration for the transfer deck."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from pathlib import Path
import random
import sys

from mission_audit import read, require, sha
from mission_pilot import acquire, atomic_json, conditions, run_job
from mission_scene import FIXTURE, Mission, ROOT
from run_mission_learning import compile_cart

PROTOCOL = ROOT / "config/warehouse-energy/mission-transfer-deck-v3.json"
PHASES = {"adapt": ("train", "validation", "calibration"), "test": ("later", "legacy")}


def layouts(protocol, block):
    start, count = protocol["blocks"][block]
    sides = ["left", "right"] * (count // 2)
    random.Random(start).shuffle(sides)
    for index, side in enumerate(sides):
        seed = start + index
        fixture = conditions(seed, "bay")
        if appearance := protocol.get("appearance"):
            lighting = random.Random(seed + 701)
            fixture["ambient_light"] = lighting.uniform(*appearance["ambient_light"])
            fixture["floor_brightness"] = lighting.uniform(*appearance["floor_brightness"])
        rng = random.Random(seed + 500)
        if block != "legacy":
            fixture["transfer_deck"] = dict(
                side=side,
                color=f".035 {rng.uniform(.36,.55):.3f} {rng.uniform(.66,.87):.3f} 1",
                empty_mps=rng.uniform(*protocol["deck_empty_mps"]),
                loaded_mps=rng.uniform(*protocol["deck_loaded_mps"]),
                shared_mps=rng.uniform(*protocol["shared_lane_mps"]),
            )
        yield dict(
            seed=seed,
            group=f"bay-{seed}",
            block=block,
            overrides=fixture,
            slow_side=side if block == "legacy" else "clear",
        )


def jobs(protocol, phase, shard, workers):
    groups = [g for block in PHASES[phase] for g in layouts(protocol, block)]
    for g in groups[shard::workers]:
        for load in protocol["payloads_kg"]:
            pair = f"{g['group']}-p{int(2*load)}"
            for side in ("left", "right") if (g["seed"] + int(2 * load)) % 2 else ("right", "left"):
                case = Mission(pair + "-" + side, "bay_reset", side, "clear", g["slow_side"])
                yield dict(
                    **g,
                    task="bay",
                    pair=pair,
                    case=case._asdict(),
                    regime="deck" if "transfer_deck" in g["overrides"] else g["slow_side"],
                ) | {"overrides": dict(g["overrides"], payload_kg=load)}


def collect(a):
    protocol = read(a.protocol)
    require(a.workers > 0 and 0 <= a.shard < a.workers, "Invalid shard")
    a.output = a.output.resolve()
    a.output.mkdir(parents=True, exist_ok=True)
    work = list(jobs(protocol, a.phase, a.shard, a.workers))
    if a.attempt:
        job = next(j for j in work if j["case"]["name"] == a.mission)
        acquire(a, job, a.output / a.attempt)
        return
    with (a.output / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        plan = dict(
            protocol_sha256=sha(a.protocol),
            fixture_sha256=sha(FIXTURE),
            phase=a.phase,
            shard=a.shard,
            workers=a.workers,
            rtf=a.rtf,
            jobs=work,
            source_sha256={
                n: sha(Path(__file__).with_name(n))
                for n in (
                    "transfer_deck.py",
                    "mission_scene.py",
                    "mission_trial.py",
                    "mission_audit.py",
                    "mission_pilot.py",
                    "run_mission_learning.py",
                )
            },
        )
        f = a.output / "plan.json"
        require(not f.exists() or read(f) == plan, "Acquisition plan changed")
        atomic_json(f, plan)
        compile_cart(a.output)
        cmd = [
            sys.executable,
            __file__,
            "collect",
            a.phase,
            "--protocol",
            str(a.protocol.resolve()),
            "--output",
            str(a.output),
            "--shard",
            str(a.shard),
            "--workers",
            str(a.workers),
            "--rtf",
            str(a.rtf),
        ]
        with ThreadPoolExecutor(max_workers=a.jobs) as executor:
            ok = list(executor.map(lambda job: run_job(a, job, cmd), work))
        require(all(ok), "Incomplete deck collection")


def drive(a):
    from mission_client import ENDPOINT
    from run_mission_motion import main

    spec = next(layouts(read(PROTOCOL), "later"))
    ids = read(a.identities)
    endpoint = ENDPOINT.replace("warehouse-mission-v1", "warehouse-mission-" + a.version)
    if a.checkpoint_service:
        # Only the KServe hostname changes; the model's prediction path stays versioned.
        endpoint = endpoint.replace("-predictor.", "-" + ids[a.version]["model_sha256"][:12] + "-predictor.")
    a.scenario = f"deck-{a.version}-p{int(2*a.payload)}"
    main(
        a,
        mission_spec=dict(
            traffic=dict(seed=spec["seed"] + 10000, regime="quiet"),
            bay=dict(seed=spec["seed"], payloads_kg=[a.payload]),
            slow_side="clear",
            bay_overrides=spec["overrides"],
        ),
        served_identity=ids[a.version],
        served_endpoint=endpoint,
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="action", required=True)
    c = sub.add_parser("collect")
    c.add_argument("phase", choices=PHASES)
    c.add_argument("--protocol", type=Path, default=PROTOCOL)
    c.add_argument("--shard", type=int, required=True)
    c.add_argument("--workers", type=int, required=True)
    c.add_argument("--jobs", type=int, default=2)
    c.add_argument("--attempt")
    c.add_argument("--mission")
    d = sub.add_parser("drive")
    d.add_argument("version", choices=("v1", "v3"))
    d.add_argument("payload", type=float, choices=(0.0, 0.5))
    d.add_argument("identities", type=Path)
    d.add_argument("--checkpoint-service", action="store_true", help="Use the service named for this checkpoint's digest")
    for q in (c, d):
        q.add_argument("--output", type=Path, required=True)
        q.add_argument("--rtf", type=float, default=5)
    args = p.parse_args()
    if args.action == "collect":
        collect(args)
    else:
        import os, traceback

        try:
            drive(args)
        except BaseException:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)
        os._exit(0)

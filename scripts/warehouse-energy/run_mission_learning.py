#!/usr/bin/env python3
"""Record or independently audit the first warehouse mission-learning milestone."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import shlex
import subprocess
import sys
import uuid

from mission_scene import FIXTURE, SOURCE, build, cases, write_json


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def trial(args, case, cfg, directory=None, metadata=None, *, decision=None):
    from mission_trial import execute
    directory = directory or args.output / case.name
    directory.mkdir()
    design = dict(mission=case.name, route=case.route, side=case.side, traffic=case.traffic, slow_side=case.slow_side,
                  seed=args.seed, fixture_sha256=digest(FIXTURE), source_sha256=digest(SOURCE),
                  plugin_sha256=digest(Path("/work/libWarehouseTelemetry.so")),
                  cart_plugin_sha256=digest(args.output/"libMissionCart.so"),
                  payload_kg=cfg["payload_kg"], pair=case.name.rsplit("-", 1)[0],
                  attempt_id=uuid.uuid4().hex, code_sha256={p: digest(Path(__file__).with_name(p))
                  for p in ("mission_scene.py", "mission_trial.py", "run_mission_learning.py",
                            "build_fixture.py", "build_navigation.py", "MissionCart.cc", "WarehouseTelemetry.cc")})
    if metadata:
        write_json(directory/"effective-fixture.json", cfg)
        design.update(metadata, effective_fixture_sha256=digest(directory/"effective-fixture.json"))
    write_json(directory/"design.json", design)
    build(cfg, SOURCE, directory, "undecided" if decision and case.route != "bay_reset" else case.route, case.slow_side, case.traffic, args.seed, args.rtf)
    if decision is None:
        execute(directory, cfg, case, args.seed)
    else:
        from functools import partial
        from mission_trial import follow
        execute(directory, cfg, case, args.seed, driver=partial(follow, choose=decision))
        case = decision.executed_case
        design.update(mission=case.name, route=case.route, side=case.side)
        write_json(directory/"design.json", design)
    from mission_audit import artifact_hashes
    write_json(directory/"artifacts-sha256.json", artifact_hashes(directory))


def compile_cart(output):
    flags = shlex.split(subprocess.check_output(["pkg-config", "--cflags", "--libs", "gz-sim8", "gz-plugin2-register"],
                                                text=True))
    subprocess.run(["g++", "-std=c++17", "-shared", "-fPIC", str(Path(__file__).with_name("MissionCart.cc")),
                    "-o", str(output/"libMissionCart.so"), *flags], check=True)


def main():
    if sys.argv[1:2] == ["collect"]:
        from mission_pilot import collect_main
        collect_main(sys.argv[2:])
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["smoke", "controls", "audit"])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seed", type=int, default=17)
    parser.add_argument("--rtf", type=float, default=4.)
    parser.add_argument("--case", help=argparse.SUPPRESS)
    args = parser.parse_args()
    args.output = args.output.resolve()
    if args.action == "audit":
        from mission_audit import audit
        audit(args.output)
        return
    if not shutil.which("gz") or not Path("/work/libWarehouseTelemetry.so").is_file():
        parser.error("Run acquisition in the pinned Gazebo runtime with /work/libWarehouseTelemetry.so")
    if args.rtf <= 0:
        parser.error("rtf must be positive")
    cfg = json.loads(FIXTURE.read_text())
    matrix = cases(args.seed, controls=args.action == "controls")
    if args.case:
        trial(args, next(c for c in matrix if c.name == args.case), cfg)
        return
    args.output.mkdir(parents=True, exist_ok=False)
    compile_cart(args.output)
    shutil.copyfile(FIXTURE, args.output/"fixture.json")
    manifest = dict(status="incomplete", seed=args.seed, series=args.action, fixture_sha256=digest(FIXTURE), missions=[])
    write_json(args.output/"manifest.json", manifest)
    for case in matrix:
        print(f"Recording {case.name}", flush=True)
        env = dict(os.environ, GZ_PARTITION="mission_" + uuid.uuid4().hex, GZ_IP="127.0.0.1")
        result = subprocess.run([sys.executable, __file__, args.action, "--seed", str(args.seed),
                                 "--output", str(args.output), "--rtf", str(args.rtf), "--case", case.name], env=env)
        record = dict(name=case.name, status="recorded" if result.returncode == 0 else "failed")
        if result.returncode == 0:
            record["artifacts_sha256"] = digest(args.output/case.name/"artifacts-sha256.json")
        manifest["missions"].append(record)
        write_json(args.output/"manifest.json", manifest)
        result.check_returncode()
    from mission_audit import audit
    audit(args.output)
    manifest["status"] = "audited"
    write_json(args.output/"manifest.json", manifest)


if __name__ == "__main__":
    main()

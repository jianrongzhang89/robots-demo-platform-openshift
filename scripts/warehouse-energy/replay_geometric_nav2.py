"""Ask the unmodified Nav2 geometric planner for each matched bay's observed entry pose."""
import argparse
import contextlib
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

import numpy as np
from PIL import Image
from mission_audit import read, require, sha
from mission_scene import write_json


def replay(shard, output, blocks):
    import rclpy
    from mission_navigation import Navigation, configure, wait

    plan = read(shard / "plan.json")
    accepted = {
        r["mission"]: shard / r["directory"]
        for r in (read(f) for f in shard.glob("*.receipt.json"))
        if r["status"] == "accepted"
    }
    jobs = [
        j for j in plan["jobs"] if j["block"] in blocks and j["task"] == "bay" and j["case"]["side"] == "left"
    ]
    if not jobs:
        write_json(output, [])
        return
    import tempfile

    with tempfile.TemporaryDirectory(dir=output.parent) as tmp, contextlib.ExitStack() as stack:
        d = Path(tmp)
        first = accepted[jobs[0]["case"]["name"]]
        cfg = read(first / "effective-fixture.json")
        (d / "map.pgm").write_bytes((first / "map.pgm").read_bytes())
        configure(d, cfg)
        rclpy.init()
        nav = Navigation(d, cfg)
        root = Path("/opt/ros/jazzy/lib")
        cmds = [
            [root / "nav2_planner/planner_server", "--ros-args", "--params-file", d / "planner.yaml"],
            [
                root / "nav2_lifecycle_manager/lifecycle_manager",
                "--ros-args",
                "-p",
                "autostart:=true",
                "-p",
                "node_names:=[planner_server]",
            ],
        ]
        children = []

        def stop():
            for c in children:
                if c.poll() is None:
                    os.killpg(c.pid, signal.SIGTERM)
            for c in children:
                try:
                    c.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    os.killpg(c.pid, signal.SIGKILL)
                    c.wait()

        stack.callback(stop)
        for i, cmd in enumerate(cmds):
            log = stack.enter_context((output.parent / f"geometry-ros-{i}.log").open("w"))
            children.append(
                subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
            )
        wait(lambda: nav.costmap is not None and nav.action.server_is_ready(), 40, "Nav2 readiness")
        rows = []
        for job in jobs:
            run = accepted[job["case"]["name"]]
            obs = read(run / "examples.json")["inputs"]["bay_entry"]["telemetry"]
            nav.pose = [float(obs[k]) for k in ("x_m", "y_m", "yaw_rad")]
            with Image.open(run / "map.pgm") as img:
                nav.base = np.where(np.array(img)[::-1, :] > 0, 0, 100).astype("int8")
            sent = time.monotonic()
            nav.send_grid(nav.geometry, nav.base)
            # A completed map update must represent every current surveyed occupied and free cell.
            wait(
                lambda: nav.cost_time > sent and np.array_equal(nav.costmap == 254, nav.base == 100),
                4,
                "Geometric Nav2 costmap differs from the recorded occupancy",
            )
            path = nav.plan(None)
            middle = [y for x, y in path if 14 < x < 15]
            require(middle and (min(middle) > 0.5 or max(middle) < -0.5), "Ambiguous geometric path")
            proof = nav.plan_proof
            require(
                proof["occupied_preserved"]
                and proof["advisory_cost_occupancy"] == 0
                and proof["changed_free_cells"] == 0,
                "Advisory active in geometric baseline",
            )
            rows.append(
                dict(
                    block=job["block"],
                    group=job["group"],
                    pair=job["pair"],
                    side="left" if min(middle) > 0 else "right",
                    map_sha256=sha(run / "map.pgm"),
                    entry=nav.pose,
                    path=path,
                )
            )
        write_json(output, rows)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("shard", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("blocks", nargs="+")
    a = p.parse_args()
    try:
        replay(a.shard, a.output, a.blocks)
    except BaseException:
        import traceback

        traceback.print_exc()
        sys.stderr.flush()
        os._exit(1)
    sys.stdout.flush()
    os._exit(0)

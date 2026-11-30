"""Rebuild decision examples from measured Gazebo poses, pixels, carts and power."""
import csv
import hashlib
import json
import math
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np
from PIL import Image

from mission_scene import cases, pallet_distance, speed_limit, write_json


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read(path):
    return json.loads(path.read_text())


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def artifact_hashes(directory):
    return {p.name: sha(p) for p in sorted(directory.iterdir())
            if p.is_file() and p.name not in ("artifacts-sha256.json", "examples.json")}


def table(path):
    with path.open() as file:
        rows = list(csv.DictReader(file))
    require(len(rows) >= 2, f"Missing samples in {path.name}")
    data = {k: np.array([float(r[k]) for r in rows]) for k in rows[0]}
    require(all(np.isfinite(col).all() for col in data.values()), f"Invalid sample in {path.name}")
    return data


def rigid_transform(xyz, quat):
    x, y, z, w = quat
    matrix = np.eye(4)
    matrix[:3, :3] = [[1-2*(y*y+z*z), 2*(x*y-z*w), 2*(x*z+y*w)],
                      [2*(x*y+z*w), 1-2*(x*x+z*z), 2*(y*z-x*w)],
                      [2*(x*z-y*w), 2*(y*z+x*w), 1-2*(x*x+y*y)]]
    matrix[:3, 3] = xyz
    return matrix


def sdf_transform(value):
    x, y, z, r, p, a = map(float, value.split())
    cr, cp, ca = [math.cos(v/2) for v in (r, p, a)]
    sr, sp, sa = [math.sin(v/2) for v in (r, p, a)]
    return rigid_transform([x, y, z], [sr*cp*ca-cr*sp*sa, cr*sp*ca+sr*cp*sa,
                                        cr*cp*sa-sr*sp*ca, cr*cp*ca+sr*sp*sa])


def observations(directory, poses, energy, times, cfg, *, decisions=("dispatch", "bay_entry")):
    captures, info = read(directory/"captures.json"), read(directory/"calibration.json")
    sdf = ET.parse(directory/"world.sdf")
    mount = sdf_transform(sdf.findtext(".//model[@name='robot_1']/link[@name='camera_link']/pose"))
    optical = sdf_transform("0 0 0 -1.57079632679 0 -1.57079632679")
    fixed = sdf_transform(sdf.findtext(".//model[@name='crossing_camera']/pose")) @ optical
    inputs = {}
    for decision, streams in (("dispatch", ["fixed"]), ("bay_entry", ["rgb", "depth"])):
        if decision not in decisions:
            continue
        capture = captures[decision]
        cutoff = times[decision]
        require(capture["cutoff_s"] == cutoff, f"{decision} cutoff differs from its event")
        frames = capture["frames"]
        require(set(f["stream"] for f in frames) == set(streams), f"Missing {decision} stream")
        calibration = info["fixed" if decision == "dispatch" else "onboard"]
        require(len(calibration["K"]) == 9 and calibration["K"][0] > 0 and
                calibration["t"] <= min(f["t"] for f in frames), "Camera calibration unavailable at capture")
        stamps = {}
        for stream in streams:
            stamps[stream] = [f["t"] for f in frames if f["stream"] == stream]
            ts = stamps[stream]
            require(len(ts) >= 3 and all(b > a for a, b in zip(ts, ts[1:])) and
                    cutoff-1.5 <= ts[0] and cutoff-.65 <= ts[-1] <= cutoff, "Invalid pre-decision clip")
        if decision == "bay_entry":
            require(stamps["rgb"] == stamps["depth"], "Unpaired RGB-D exposures")
        for f in frames:
            require(Path(f["file"]).name == f["file"], "Invalid camera artifact name")
            path = directory/f["file"]
            idx = int(np.searchsorted(poses["t"], f["t"], side="right")) - 1
            require(idx >= 0 and f["t"]-poses["t"][idx] <= .18, "Missing capture-time pose")
            if f["stream"] == "depth":
                pixels = np.load(path, allow_pickle=False)
                require(pixels.dtype == np.float32 and (np.isfinite(pixels) & (pixels > 0)).any(),
                        "Depth frame lacks measured ranges")
            else:
                with Image.open(path) as image:
                    pixels = np.array(image.convert("RGB"))
                require(pixels.max() > pixels.min(), "Blank camera frame")
            require(list(pixels.shape[:2]) == [calibration["height"], calibration["width"]], "Image size mismatch")
            pose = rigid_transform([poses[k][idx] for k in ("x", "y", "z")],
                                   [poses[k][idx] for k in ("qx", "qy", "qz", "qw")])
            f["world_T_optical"] = (fixed if decision == "dispatch" else pose @ mount @ optical).tolist()
            f["pose_t"] = float(poses["t"][idx])
        idx = int(np.searchsorted(poses["t"], cutoff, side="right")) - 1
        require(idx > 0 and cutoff-poses["t"][idx] <= .18, "Missing decision telemetry")
        ei = int(np.searchsorted(energy["sim_s"], cutoff, side="right")) - 1
        require(ei >= 0 and cutoff-energy["sim_s"][ei] < .2, "Missing decision power sample")
        dt = poses["t"][idx]-poses["t"][idx-1]
        speed = math.hypot(*(poses[k][idx]-poses[k][idx-1] for k in ("x", "y")))/dt
        inputs[decision] = dict(cutoff_s=cutoff, frames=frames, calibration=calibration,
                                telemetry=dict(pose_s=float(poses["t"][idx]), x_m=poses["x"][idx],
                                               y_m=poses["y"][idx], yaw_rad=poses["yaw"][idx],
                                               speed_mps=speed, payload_kg=cfg["payload_kg"],
                                               energy_sample_s=energy["sim_s"][ei],
                                               soc_fraction=energy["soc_fraction"][ei], battery_w=energy["battery_w"][ei]))
    return inputs


def check_bay_cue(directory, frames, slow_side):
    """Inspect the fixture's orange loading marker after recording, including clear clips."""
    for f in frames:
        if f["stream"] != "rgb":
            continue
        with Image.open(directory/f["file"]) as image:
            red, green, blue = np.array(image.convert("RGB"), dtype=float).transpose(2, 0, 1)
        marker = (red > 110) & (red > 1.65*green) & (green > 1.5*blue)
        left, right = np.hsplit(marker, 2)
        visible = [half.mean() > .005 for half in (left, right)]
        require(visible == [slow_side == "left", slow_side == "right"], "Bay cue disagrees with the scene")


def audit_trial(directory, cfg, case, seed):
    d = read(directory/"design.json")
    require([d[k] for k in ("mission", "route", "side", "traffic", "slow_side")] == list(case)
            and d["seed"] == seed, "Conditions differ from planned trial")
    poses, energy = table(directory/"pose.csv"), table(directory/"energy.csv")
    events = read(directory/"events.json")
    times = {}
    for key in ("dispatch", "bay_entry", "arrival"):
        matches = [e["t"] for e in events if e["event"] == key]
        require(len(matches) == 1, f"Expected one {key} event")
        times[key] = matches[0]
    start, entry, end = (times[k] for k in ("dispatch", "bay_entry", "arrival"))
    require(start == cfg["dispatch_s"] and start < entry < end, "Invalid mission window")
    for t in (poses["t"], energy["sim_s"]):
        require(np.all(np.diff(t) > 0) and t[0] <= start and t[-1] >= end, "Incomplete time series")
    et = energy["sim_s"]
    window = (et > start) & (et <= end)
    require(np.max(np.diff(et[window])) < .2, "Gap in power measurements")
    # Integrate partial first and last samples at the same boundaries as the dispatch and arrival events.
    seconds = np.maximum(0., np.minimum(et, end)-np.maximum(et-energy["dt_s"], start))
    require(abs(sum(seconds)-(end-start)) < .001, "Energy intervals do not cover the mission")
    battery_w = (np.maximum(0., energy["left_rad_s"]*energy["left_nm"]) +
                 np.maximum(0., energy["right_rad_s"]*energy["right_nm"]))/cfg["efficiency"] + cfg["auxiliary_w"]
    wh = float(np.dot(battery_w, seconds)/3600)
    metered = float(np.diff(np.interp([start, end], et, energy["cumulative_wh"]))[0])
    require(abs(wh-metered) < 1e-6, "Wheel telemetry and cumulative modeled Wh disagree")
    t, x, y = (poses[k] for k in ("t", "x", "y"))
    require(math.hypot(np.interp(end, t, x)-cfg["nodes"]["arrival"][0], np.interp(end, t, y)) < .06,
            "Arrival pose disagrees with event")
    local = (x > 14) & (x < 15) & (t >= entry) & (t <= end)
    require(local.any(), "Robot did not pass the pallet")
    executed_side = "left" if np.mean(y[local]) > 0 else "right"
    require(executed_side == d["side"] and np.min(np.abs(y[local])) > .5, "Wrong bay path")
    middle_speed = float(np.ptp(x[local])/np.ptp(t[local]))
    cap = speed_limit(cfg, d["slow_side"], 14.5, .72 if executed_side == "left" else -.72)
    require(.8*cap <= middle_speed <= 1.15*cap, "Measured bay speed disagrees with depot rule")
    clearance = min(pallet_distance(cfg, a, b) for a, b in zip(x[t >= entry], y[t >= entry])) - cfg["robot_envelope_radius_m"]
    require(clearance > 0, "Pallet footprint clearance violated")
    corridor = (x > 4) & (x < 10) & (t < entry)
    if d["route"] == "bay_reset":
        require(not corridor.any() and abs(x[0]-cfg["nodes"]["rejoin"][0]) < .08, "Incorrect bay reset")
    else:
        require(corridor.any() and max(abs(y[corridor]-(2 if d["route"] == "bypass" else 0))) < .35,
                "Measured aisle disagrees with forced route")
    wait = 0.
    for i, cx in enumerate(cfg["crossings_x_m"]):
        cart = table(directory/f"cart-{i}.csv")
        require(cart["t"][-1] >= end-.15 and max(abs(cart["x"]-cx)) < .02, "Missing physical cart trace")
        require(abs(np.interp(start, cart["t"], cart["y"])) < .05 if d["traffic"] == "busy"
                else max(abs(cart["y"]-cfg["cart_park_y_m"])) < .02, "Cart scene differs from schedule")
        cart_y = np.interp(t, cart["t"], cart["y"])
        require(not np.any((abs(cart_y-y) < .55) & (abs(x-cx) < .49)), "Robot encroached on cart footprint")
        marks = [e for e in events if e.get("crossing") == i]
        if marks:
            require([m["event"] for m in marks] == ["yield", "stop", "release"], "Incomplete hold")
            a, b = marks[1]["t"], marks[2]["t"]
            held = (t >= a) & (t < b)
            require(held.any() and b > a and max(x[held]) < cx-.45 and np.ptp(x[held]) < .05,
                    "Hold lacks a stationary pose behind the crossing")
            require(abs(np.interp(a, cart["t"], cart["y"])) < .65 and
                    abs(np.interp(b, cart["t"], cart["y"])) >= .62, "Hold disagrees with measured cart release")
            wait += b-a
    if d["traffic"] == "busy" and d["route"] == "direct" and cfg.get("regime") != "quiet":
        require(wait > 0, "Missing direct-aisle wait")
    else:
        require(wait == 0, "Unexpected crossing wait")
    inputs = observations(directory, poses, energy, times, cfg)
    if "transfer_deck" in cfg:
        for frame in inputs["bay_entry"]["frames"]:
            if frame["stream"] == "rgb":
                with Image.open(directory/frame["file"]) as image:
                    pixels = np.asarray(image.convert("RGB"), dtype=float)
                red, green, blue = pixels.transpose(2, 0, 1)
                cyan = (blue > 70) & (green > 1.45*red) & (blue > 1.6*red)
                areas = [mask.mean() for mask in np.hsplit(cyan, 2)]
                require(max(areas) > .005 and (areas[0] > areas[1]) == (cfg["transfer_deck"]["side"] == "left"),
                        "Transfer deck disagrees with the pre-entry camera")
    else:
        check_bay_cue(directory, inputs["bay_entry"]["frames"], d["slow_side"])
    label = dict(route=d["route"], side=executed_side, wait_s=wait, bay_s=end-entry,
                 delivery_s=end-start, modeled_wh=wh, pallet_clearance_m=clearance,
                 bay_middle_speed_mps=middle_speed)
    write_json(directory/"examples.json", dict(inputs=inputs, outcomes=label))
    return dict(mission=d["mission"], **label, bay_entry=inputs["bay_entry"]["telemetry"],
                bay_entry_s=entry, frames={k: len(v["frames"]) for k, v in inputs.items()})


def audit(directory):
    manifest = read(directory/"manifest.json")
    require(manifest["series"] in ("smoke", "controls"), "Unexpected series")
    require(sha(directory/"fixture.json") == manifest["fixture_sha256"], "Changed fixture")
    cfg = read(directory/"fixture.json")
    matrix = cases(manifest["seed"], controls=manifest["series"] == "controls")
    records = [(c.name, "recorded") for c in matrix]
    require([(m["name"], m["status"]) for m in manifest["missions"]] == records, "Incomplete series")
    rows = []
    for case, record in zip(matrix, manifest["missions"]):
        run = directory/case.name
        require(sha(run/"artifacts-sha256.json") == record["artifacts_sha256"], "Changed artifact manifest")
        require(artifact_hashes(run) == read(run/"artifacts-sha256.json"), f"{run.name} raw artifacts changed")
        require(read(run/"design.json")["fixture_sha256"] == manifest["fixture_sha256"], "Trial fixture changed")
        rows.append(audit_trial(run, cfg, case, manifest["seed"]))
    check_bay_resets(rows)
    write_json(directory/"label-audit.json", dict(status="pass", auditor_sha256=sha(Path(__file__)), trials=rows))
    return rows


def check_bay_resets(rows):
    group = [r for r in rows if r["route"] == "bay_reset"]
    for key, tolerance in (("x_m", .04), ("y_m", .04), ("yaw_rad", .04), ("speed_mps", .035)):
        require(np.ptp([r["bay_entry"][key] for r in group]) < tolerance, "Unmatched bay entry " + key)
    require(np.ptp([r["bay_entry_s"] for r in group]) < .6, "Unmatched bay entry clocks")


def compare(smoke, controls):
    """Apply independent clear-route and mirrored-zone controls to the four smoke runs."""
    first, other = read(smoke/"manifest.json"), read(controls/"manifest.json")
    require(first["series"] == "smoke" and other["series"] == "controls" and
            (first["seed"], first["fixture_sha256"]) == (other["seed"], other["fixture_sha256"]),
            "Controls must match the smoke seed and fixture")
    main_rows, reference_rows = audit(smoke), audit(controls)
    check_bay_resets(main_rows + reference_rows)
    baseline = read(smoke/first["missions"][0]["name"]/"design.json")
    for path, manifest in ((smoke, first), (controls, other)):
        for record in manifest["missions"]:
            design = read(path/record["name"]/"design.json")
            for field in ("payload_kg", "code_sha256", "source_sha256", "plugin_sha256"):
                require(design[field] == baseline[field], "Different acquisition conditions: " + field)
    busy, clear = main_rows[:2], reference_rows[:2]
    aisle = {}
    for name, pair in (("busy", busy), ("clear", clear)):
        direct, bypass = pair
        aisle[name] = dict(direct_wh=direct["modeled_wh"], bypass_wh=bypass["modeled_wh"],
                           direct_wait_s=direct["wait_s"], direct_minus_bypass_wh=direct["modeled_wh"]-bypass["modeled_wh"])
    require(aisle["busy"]["direct_minus_bypass_wh"] > 0 > aisle["clear"]["direct_minus_bypass_wh"],
            "The cheaper aisle did not switch between clear and busy traffic")
    clear_times = {r["side"]: r["bay_s"] for r in reference_rows[2:4]}
    local = []
    for path, pair in ((smoke, main_rows[2:]), (controls, reference_rows[4:])):
        slow = read(path/pair[0]["mission"]/"design.json")["slow_side"]
        by_side = {r["side"]: r for r in pair}
        fast = "left" if slow == "right" else "right"
        require(by_side[slow]["bay_s"] > by_side[fast]["bay_s"], "Mirrored bay choice did not switch")
        local.append(dict(slow_side=slow, faster_side=fast,
                          measured_s={side: r["bay_s"] for side, r in by_side.items()},
                          extra_over_clear_s={side: r["bay_s"]-clear_times[side] for side, r in by_side.items()}))
    result = dict(status="pass", seed=first["seed"], fixture_sha256=first["fixture_sha256"], auditor_sha256=sha(Path(__file__)),
                  smoke_manifest_sha256=sha(smoke/"manifest.json"), controls_manifest_sha256=sha(controls/"manifest.json"),
                  aisle=aisle, bay_clear_s=clear_times, bay=local)
    write_json(smoke/"comparison.json", result)
    return result


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("series", type=Path)
    parser.add_argument("--controls", type=Path, help="Match the clear aisles and mirrored bay to a smoke series")
    options = parser.parse_args()
    if options.controls:
        print(json.dumps(compare(options.series, options.controls), indent=2))
    else:
        audit(options.series)

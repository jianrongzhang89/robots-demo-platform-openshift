"""Flat warehouse and repeatable forced actions for the mission-learning smoke test."""
import json
import math
import random
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import NamedTuple

from build_fixture import box, element, plugin, robot
from build_navigation import distance_to_segment


ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "config/warehouse-energy/mission-learning-v1.json"
SOURCE = ROOT / "docs/validation/warehouse-energy/phase-0/baseline-20261116/phase8-multilevel-hotel.world"


class Mission(NamedTuple):
    name: str
    route: str
    side: str
    traffic: str
    slow_side: str


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")


def cases(seed, controls=False):
    rng = random.Random(seed)
    slow = rng.choice(["left", "right"])
    opposite = "left" if slow == "right" else "right"
    if controls:
        return [Mission("clear-" + route, route, "left", "clear", "clear") for route in ("direct", "bypass")] + [
            Mission(f"{zone}-{side}", "bay_reset", side, "clear", zone)
            for zone in ("clear", opposite) for side in ("left", "right")]
    return [Mission("aisle-" + route, route, "left", "busy", "clear") for route in ("direct", "bypass")] + [
        Mission("bay-" + side, "bay_reset", side, "clear", slow) for side in ("left", "right")]


def release_times(cfg, seed):
    rng = random.Random(seed)
    jitter = cfg["release_jitter_s"]
    return [t + rng.randint(-jitter, jitter) for t in cfg["busy_release_after_dispatch_s"]]


def cart_y(t, release, parked, traffic):
    """Seconds since dispatch. A busy cart enters, dwells, then clears in 4 s."""
    if traffic == "clear":
        return parked
    approach = min(1., max(0., (t + 6.) / 6.))
    departure = min(1., max(0., (t - release) / 4.))
    return parked * (1. - approach + departure)


def bay_path(side):
    return [f"{side}_in", f"{side}_out", "arrival"]


def speed_limit(cfg, slow_side, x, y):
    lo, hi = cfg["slow_zone_x_m"]
    if "transfer_deck" in cfg and lo <= x <= hi and abs(y) >= cfg["slow_zone_inner_y_m"]:
        deck = cfg["transfer_deck"]
        on_deck = (y > 0) == (deck["side"] == "left")
        if on_deck:
            return deck["loaded_mps"] if cfg["payload_kg"] > 0 else deck["empty_mps"]
        return deck["shared_mps"]
    if slow_side != "clear" and lo <= x <= hi:
        lateral = y if slow_side == "left" else -y
        if lateral >= cfg["slow_zone_inner_y_m"]:
            return cfg["slow_speed_mps"]
    return cfg["speed_mps"]


def matte(link, rgba):
    material = element(link.find("visual"), "material")
    for tag in ("ambient", "diffuse"):
        element(material, tag, rgba)
    element(material, "specular", "0 0 0 1")


def colored_box(world, name, x, y, size, rgba, collision=True):
    box(world, name, x, y, size[2], *size)
    link = world.find(f"model[@name='{name}']/link")
    if not collision:
        link.remove(link.find("collision"))
    matte(link, rgba)


def build(cfg, source, directory, route, slow, traffic, seed, rtf):
    sdf = ET.Element("sdf", version="1.9")
    world = element(sdf, "world", name="warehouse")
    physics = element(world, "physics", name="step", type="ignored")
    element(physics, "max_step_size", 0.002)
    element(physics, "real_time_factor", rtf)
    for filename, name in [("physics", "Physics"), ("user-commands", "UserCommands"),
                           ("scene-broadcaster", "SceneBroadcaster"), ("sensors", "Sensors")]:
        values = {"render_engine": "ogre2"} if name == "Sensors" else {}
        plugin(world, f"gz-sim-{filename}-system", f"gz::sim::systems::{name}", values)
    scene = element(world, "scene")
    ambient = cfg.get("ambient_light", .85)
    element(scene, "ambient", f"{ambient} {ambient} {ambient} 1")
    element(scene, "background", "0.25 0.27 0.30 1")
    light = element(world, "light", name="sun", type="directional")
    element(light, "direction", "-0.3 0.2 -0.9")
    element(light, "diffuse", "0.8 0.8 0.8 1")
    element(light, "specular", "0 0 0 1")
    box(world, "floor", 8, 0, 0, 22, 8)
    brightness = cfg.get("floor_brightness", 1.)
    floor_color = " ".join(str(channel * brightness) for channel in (.42, .45, .46))
    matte(world.find("model[@name='floor']/link"), floor_color + " 1")
    for sign in (-1, 1):
        colored_box(world, f"direct_edge_{sign}", 7, sign*.58, [9, .035, .002], ".8 .8 .8 1", False)
        colored_box(world, f"bay_edge_{sign}", 14.45, sign*1.22, [3, .045, .002], ".8 .8 .8 1", False)
    colored_box(world, "pallet", *cfg["pallet"]["center"], cfg["pallet"]["size"], "0.40 0.19 0.05 1")
    if "transfer_deck" in cfg:
        deck = cfg["transfer_deck"]
        sign = 1 if deck["side"] == "left" else -1
        # These painted surfaces and curb panels are visuals. Speed enforcement belongs to the controller.
        x = cfg["marker_x_m"]
        colored_box(world, "transfer_deck", x+.18, sign*.76, [1.90,.64,.006], deck["color"], False)
        colored_box(world, "deck_curb_panel", x+.18, sign*1.15, [.94,.07,.35], deck["color"], False)
        for stripe in range(5):
            colored_box(world, f"rib_{stripe}", x-.48+stripe*.32, sign*.76, [.035,.64,.009], ".64 .68 .66 1", False)
            colored_box(world, f"shared_lane_stripe_{stripe}", x-.48+stripe*.32, -sign*.76, [.08,.62,.006], ".88 .76 .27 1", False)
    elif slow != "clear":
        sign = 1 if slow == "left" else -1
        colored_box(world, "loading_marker", cfg.get("marker_x_m", 14), sign * 1.13, [1.1, .14, .55], "1 0.32 0.02 1")
    for i, x in enumerate(cfg["crossings_x_m"]):
        length = cfg.get("cart_lengths_m", [.48] * len(cfg["crossings_x_m"]))[i]
        colored_box(world, f"cart_{i}", x, cfg["cart_park_y_m"], [length, .55, .48], "0.08 0.45 0.78 1")
        cart = world.find(f"model[@name='cart_{i}']")
        plugin(cart, str(directory.parent/"libMissionCart.so"), "MissionCart",
               dict(dispatch=cfg["dispatch_s"], release=release_times(cfg, seed)[i],
                    busy=str(traffic == "busy").lower(), trace=str(directory/f"cart-{i}.csv")))
        colored_box(world, f"stop_line_{i}", x - cfg["stop_line_offset_m"], 0,
                    [.06, .80, .002], "0.96 0.77 0.02 1", False)
    start = cfg["nodes"]["loading" if route == "undecided" else cfg["routes"][route][0]]
    model = robot(source, cfg["payload_kg"], *start, 0, 0, sensors=True, camera_size=cfg["image_size"])
    onboard = model.find(".//sensor[@name='rgbd_camera']")
    onboard.find("update_rate").text = str(cfg["camera_hz"])
    onboard.find("always_on").text = "true"
    onboard.find("camera/horizontal_fov").text = "1.57079632679"
    world.append(model)
    mount = element(world, "model", name="crossing_camera")
    element(mount, "static", "true")
    element(mount, "pose", " ".join(map(str, cfg["fixed_camera_pose_xyzrpy"])))
    sensor = ET.fromstring(ET.tostring(onboard))
    sensor.set("name", "crossing_rgbd")
    sensor.find("topic").text = "/warehouse/fixed"
    sensor.find("gz_frame_id").text = "fixed_camera_optical_frame"
    sensor.find("camera/clip/far").text = "20"
    sensor.find("camera/horizontal_fov").text = "1.04719755"
    element(mount, "link", name="mount").append(sensor)
    ET.indent(sdf)
    ET.ElementTree(sdf).write(directory / "world.sdf", encoding="utf-8", xml_declaration=True)
    # The selected corridor admits both bay sides. The pallet stays occupied.
    nodes = cfg["nodes"]
    routes = ("direct", "bypass") if route == "undecided" else (route,)
    paths = [cfg["routes"][r] + bay_path(side) for r in routes for side in ("left", "right")]
    edges = {(a, b) for path in paths for a, b in zip(path, path[1:])}
    width, height, res = 400, 120, .05
    pixels = bytearray()
    for j in reversed(range(height)):
        for i in range(width):
            x, y = -2 + (i+.5)*res, -3 + (j+.5)*res
            free = any(distance_to_segment(x, y, nodes[a], nodes[b]) < .45 for a, b in edges)
            pixels.append(254 if free and pallet_distance(cfg, x, y) > 0 else 0)
    (directory / "map.pgm").write_bytes(f"P5\n{width} {height}\n255\n".encode() + pixels)
    (directory / "map.yaml").write_text("image: map.pgm\nresolution: 0.05\norigin: [-2, -3, 0]\n"
                                        "negate: 0\noccupied_thresh: 0.65\nfree_thresh: 0.196\n")


def pallet_distance(cfg, x, y):
    px, py = cfg["pallet"]["center"]
    sx, sy, _ = cfg["pallet"]["size"]
    return math.hypot(max(0., abs(x-px)-sx/2), max(0., abs(y-py)-sy/2))

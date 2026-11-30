"""Create the operator figure from audited camera frames, driven paths and held-out paired estimates."""
import argparse
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from PIL import Image
import numpy as np

from mission_audit import read, table


def draw(raw, deliveries, score, output):
    # Prefer an action change between versions, then one against the geometric control.
    cases = [{r["version"]: r for r in deliveries if r["index"] == i} for i in range(3)]
    chosen = max(
        cases,
        key=lambda c: (
            sum(c["v1"][k] != c["v2"][k] for k in ("route", "side")),
            c["v2"]["side"] != c["geometric"]["side"],
            c["v2"]["route"] != c["geometric"]["route"],
        ),
    )
    first = chosen["v1"]
    i = first["index"]
    fig = plt.figure(figsize=(11, 7.4), layout="constrained", facecolor="white")
    grid = fig.add_gridspec(3, 4, height_ratios=(1.15, 1.1, 0.7))
    fig.suptitle("Learning from earlier warehouse missions", fontsize=19, weight="bold")
    root = raw / f"{i}-v1"
    captures = read(root / "captures.json")
    for col, (decision, stream, title) in enumerate(
        (
            ("dispatch", "fixed", "Crossing camera at dispatch"),
            ("bay_entry", "rgb", "Robot camera at bay entry"),
        )
    ):
        ax = fig.add_subplot(grid[0, col * 2 : col * 2 + 2])
        frame = next(f for f in reversed(captures[decision]["frames"]) if f["stream"] == stream)
        with Image.open(root / frame["file"]) as image:
            ax.imshow(image)
        ax.set_title(f"{title}  ·  {frame['t']:.1f} s", fontsize=11)
        ax.axis("off")
    ax = fig.add_subplot(grid[1, :])
    colors = {"v1": "#236a88", "v2": "#c24d29", "geometric": "#575957"}
    for v in ("geometric", "v1", "v2"):
        r = chosen[v]
        pose = table(raw / f"{i}-{v}" / "pose.csv")
        ax.plot(
            pose["x"],
            pose["y"],
            color=colors[v],
            lw=3.7 if v == "v1" else 1.8,
            linestyle={"v1": "-", "v2": "--", "geometric": ":"}[v],
            label=f"{v}   {r['route']} / {r['side']}   ·   {r['modeled_wh']:.3f} modeled Wh   ·   {r['bay_s']:.1f} s in bay",
        )
    cfg = read(root / "effective-fixture.json")
    cx, cy = cfg["pallet"]["center"]
    w, h = cfg["pallet"]["size"][:2]
    ax.add_patch(plt.Rectangle((cx - w / 2, cy - h / 2), w, h, facecolor="#474b4e"))
    ax.set_aspect("equal", adjustable="datalim")
    ax.set_title(
        f"Driven paths   ·   {first['regime']} traffic   ·   {first['slow_side']}-side slow zone", fontsize=11
    )
    ax.set(xlabel="Warehouse x (m)", ylabel="y (m)")
    ax.legend(fontsize=9, loc="upper left", frameon=False)
    for col, (task, label, unit, cutoff) in enumerate(
        (("aisle", "Dispatch regret", "modeled Wh", 0.025), ("bay", "Marked bay time", "s", 5))
    ):
        ax = fig.add_subplot(grid[2, col * 2 : col * 2 + 2])
        comp = score["blocks"]["later_test"][task]["versus_v2"]["v1"]
        gain = comp["mean_gain"]
        lo, hi = comp["ci95"]
        ax.errorbar(
            [gain],
            [0],
            xerr=np.array([[max(0, gain - lo)], [max(0, hi - gain)]]),
            fmt="o",
            color=colors["v2"],
            capsize=6,
        )
        ax.axvline(0, color="#525a61", lw=1)
        ax.axvline(cutoff, color="#707a73", linestyle=":", label="Required gain")
        ax.set_ylim(-1, 1)
        ax.set_yticks([])
        ax.set_title(f"{label}   ·   {comp['groups']} groups", fontsize=11)
        ax.set_xlabel(f"v1 minus v2 ({unit}), paired 95% interval", fontsize=9)
        ax.legend(loc="upper right", fontsize=8, frameon=False)
        for s in ("top", "right", "left"):
            ax.spines[s].set_visible(False)
    fig.savefig(output, dpi=165)
    plt.close(fig)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for s in ("raw", "deliveries", "score", "output"):
        p.add_argument(s, type=Path)
    a = p.parse_args()
    draw(a.raw, read(a.deliveries), read(a.score), a.output)

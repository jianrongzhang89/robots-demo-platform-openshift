"""Reload the registered v1 checkpoint and replay validation requests from their raw pixels and telemetry."""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import zipfile

import torch

from model import MissionModel, preprocess
from train import sha, state_digest


def replay(release_dir, checkpoint, bundle, tolerance_s=0.001):
    release = json.loads((release_dir / "release.json").read_text())
    dataset = json.loads((release_dir / "dataset.json").read_text())
    fit = json.loads((release_dir / "fit.json").read_text())
    recorded = json.loads((release_dir / "validation-predictions.json").read_text())
    if sha(checkpoint) != release["files"]["v1.pt"]["sha256"]:
        raise ValueError("Checkpoint digest mismatch")
    if (
        sha(release_dir / "dataset.json") != release["dataset_sha256"]
        or sha(bundle) != dataset["blocks"]["early_validation"]["bundle_sha256"]
    ):
        raise ValueError("Validation input digest mismatch")
    saved = torch.load(checkpoint, map_location="cpu", weights_only=True)
    model = MissionModel().eval()
    model.load_state_dict(saved["state_dict"])
    if (
        state_digest(model.encoder) != fit["encoder_before_sha256"]
        or state_digest(model.heads) != fit["heads_after_sha256"]
    ):
        raise ValueError("Released weight tensors differ from the training record")
    expected = {
        (task, r["pair"], r["candidate"]): r["predicted_s"] for task, rows in recorded.items() for r in rows
    }
    errors, example = defaultdict(list), {}
    with torch.inference_mode(), zipfile.ZipFile(bundle) as z:
        for line in z.read("examples.jsonl").splitlines():
            row = json.loads(line)
            inputs, meta = row["inputs"], row["metadata"]
            task, pair = meta["task"], meta["pair"]
            side = (
                "direct"
                if task == "aisle"
                else ("left" if inputs["candidate_waypoints_xy_m"][0][1] > 0 else "right")
            )
            images, numeric = preprocess(task, inputs, z.read)
            prediction = model(task, images.unsqueeze(0), numeric.unsqueeze(0)).item()
            error = abs(prediction - expected.pop((task, pair, side)))
            if not error <= tolerance_s:
                raise ValueError(f"Prediction mismatch for {pair} {side} by {error} seconds")
            errors[task].append(error)
            if task not in example:
                example[task] = dict(
                    pair=pair,
                    candidate=side,
                    acquisition=meta["acquisition"],
                    raw_sha256=meta["raw_sha256"],
                    frame=inputs["frames"][0]["file"],
                    cutoff_s=inputs["cutoff_s"],
                    predicted_s=prediction,
                    upper_s=prediction + saved["bounds"][task]["upper_offset_s"],
                )
    if expected:
        raise ValueError("Missing validation requests")
    return dict(
        checkpoint_sha256=sha(checkpoint),
        pipeline_run=release["pipeline_run"],
        torch_version=str(torch.__version__),
        tolerance_s=tolerance_s,
        examples=example,
        replayed={task: len(vals) for task, vals in errors.items()},
        max_absolute_difference_s={task: max(vals) for task, vals in errors.items()},
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("release", "checkpoint", "bundle", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    args = p.parse_args()
    torch.set_num_threads(2)
    args.output.write_text(
        json.dumps(replay(args.release, args.checkpoint, args.bundle), indent=2, allow_nan=False) + "\n"
    )

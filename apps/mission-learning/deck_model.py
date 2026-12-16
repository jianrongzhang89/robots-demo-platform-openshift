"""Fine-tune the registered bay regressor on measured transfer-deck passages and score matched decisions."""
from collections import defaultdict
import copy
import io
import json
import math
from pathlib import Path
from statistics import mean
import zipfile

import numpy as np
from PIL import Image
import torch
from torch import nn
from model import MissionModel, SCALE, preprocess
from train import state_digest, sha

ARMS = ("v3", "vision", "telemetry")


def features(model, path):
    device = next(model.parameters()).device
    with zipfile.ZipFile(path) as z, torch.inference_mode():
        rows = [
            r
            for r in map(json.loads, z.read("examples.jsonl").splitlines())
            if r["metadata"]["task"] == "bay"
        ]
        batches = []
        for i in range(0, len(rows), 12):
            inputs = [preprocess("bay", r["inputs"], z.read) for r in rows[i : i + 12]]
            images, state = map(torch.stack, zip(*inputs))
            batches.append(model.features(images.to(device), state.to(device)))
    return (
        torch.cat(batches),
        torch.tensor([r["target"]["extra_bay_s"] for r in rows], dtype=torch.float32, device=device),
        rows,
    )


def mask(x, center, arm):
    if arm == "telemetry":
        x = x.clone()
        x[:, :512] = center[:512]
        x[:, -3:] = center[-3:]
    elif arm == "vision":
        x = x.clone()
        x[:, 512:-3] = center[512:-3]
    return x


def fit_head(model, arm, early, train, valid, cfg):
    """Condition the optimizer on training data, then fold the scaling back into the original first layer."""
    h = copy.deepcopy(model.heads["bay"])
    x = torch.cat([early[0], train[0]])
    y = torch.cat([early[1], train[1]]) / SCALE["bay"]
    z = (mask(x, h.center, arm) - h.center) / h.spread
    origin = z.mean(0)
    scale = z.std(0, unbiased=False).clamp_min(0.4)
    # One load channel competes with 512 encoder features. Give its two balanced levels adequate gradient scale.
    scale[512] /= 16
    first = h.regressor[0]
    with torch.no_grad():
        first.bias.add_(first.weight @ origin)
        first.weight.mul_(scale)
    x = (z - origin) / scale
    vx = ((mask(valid[0], h.center, arm) - h.center) / h.spread - origin) / scale
    optimizer = torch.optim.AdamW(h.parameters(), lr=cfg["head_lr"], weight_decay=0.002)
    rng = torch.Generator().manual_seed(cfg["seed"])
    history = []
    best = None
    for epoch in range(1, max(cfg["epochs"]) + 1):
        for indices in torch.randperm(len(y), generator=rng).split(24):
            estimate = h.regressor(x[indices]).flatten()
            loss = nn.functional.smooth_l1_loss(estimate, y[indices], beta=0.15)
            optimizer.zero_grad()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(h.parameters(), 4.0)
            optimizer.step()
        if epoch in cfg["epochs"]:
            with torch.no_grad():
                error = float(
                    ((h.regressor(vx).flatten() * SCALE["bay"]).clamp_min(0) - valid[1]).abs().mean()
                )
            history.append(dict(epoch=epoch, validation_mae_s=error))
            if best is None or error < best[0]:
                best = (error, epoch, copy.deepcopy(h.state_dict()))
    h.load_state_dict(best[2])
    with torch.no_grad():
        first.weight.div_(scale)
        first.bias.sub_(first.weight @ origin)
    return h, dict(selected_epoch=best[1], history=history)


def forecast(head, data, arm):
    with torch.no_grad():
        return (head(mask(data[0], head.center, arm)) * SCALE["bay"]).clamp_min(0).tolist()


def fit(parent, bundles, cfg, output):
    if sha(parent) != cfg["parent_sha256"]:
        raise ValueError("Unexpected parent checkpoint")
    saved = torch.load(parent, weights_only=True, map_location="cpu")
    model = MissionModel().eval()
    model.load_state_dict(saved["state_dict"])
    early, train, valid, calib = [
        features(model, bundles[b]) for b in ("early", "train", "validation", "calibration")
    ]
    report = dict(
        parent_sha256=sha(parent),
        encoder_sha256=state_digest(model.encoder),
        aisle_sha256=state_digest(model.heads["aisle"]),
        parent_bay_sha256=state_digest(model.heads["bay"]),
        arms={},
    )
    for arm in ARMS:
        model.load_state_dict(saved["state_dict"])
        head, record = fit_head(model, arm, early, train, valid, cfg)
        pred = forecast(head, calib, arm)
        residuals = defaultdict(list)
        for r, y, p in zip(calib[2], calib[1].tolist(), pred):
            residuals[r["metadata"]["group"]].append(y - p)
        n = len(residuals)
        rank = math.ceil(0.95 * (n + 1))
        if rank > n:
            raise ValueError("Insufficient independent calibration layouts")
        upper = sorted(max(0.0, max(v)) for v in residuals.values())[rank - 1]
        model.heads["bay"].load_state_dict(head.state_dict())
        record.update(bay_sha256=state_digest(head), upper_offset_s=upper, calibration_groups=n)
        if (
            record["bay_sha256"] == report["parent_bay_sha256"]
            or state_digest(model.encoder) != report["encoder_sha256"]
            or state_digest(model.heads["aisle"]) != report["aisle_sha256"]
        ):
            raise ValueError("Unexpected fine-tuned parameters")
        bounds = dict(saved["bounds"], bay=dict(upper_offset_s=upper, groups=n, rank=rank, nominal=0.95))
        torch.save(
            dict(
                format="warehouse-deck-v3",
                arm=arm,
                parent_sha256=sha(parent),
                state_dict=model.state_dict(),
                physics=saved["physics"],
                bounds=bounds,
            ),
            output / (arm + ".pt"),
        )
        report["arms"][arm] = record
    (output / "fit.json").write_text(json.dumps(report, indent=2) + "\n")


def evaluate(parent, children, bundles, cfg):
    models = {"v1": parent, **children}
    model = MissionModel().eval()
    load = lambda p: torch.load(p, map_location="cpu", weights_only=True)
    model.load_state_dict(load(parent)["state_dict"])
    prefix = state_digest(model.encoder)
    scored = {}
    for block, bundle in bundles.items():
        data = features(model, bundle)
        forecasts = defaultdict(lambda: defaultdict(dict))
        for arm, file in models.items():
            model.load_state_dict(load(file)["state_dict"])
            if state_digest(model.encoder) != prefix:
                raise ValueError("Encoder cache mismatch")
            for row, p in zip(data[2], forecast(model.heads["bay"], data, arm)):
                m = row["metadata"]
                forecasts[m["pair"]][arm][m["side"]] = p
        with zipfile.ZipFile(bundle) as z:
            pairs = list(map(json.loads, z.read("pairs.jsonl").splitlines()))
            anchors = {r["metadata"]["pair"]: r["inputs"] for r in data[2]}
            for pair in pairs:
                key = pair["pair"]
                pair["forecasts_s"] = dict(forecasts[key])
                choices = {k: min(("left", "right"), key=v.get) for k, v in forecasts[key].items()}
                rgb = next(f for f in reversed(anchors[key]["frames"]) if f["stream"] == "rgb")
                with Image.open(io.BytesIO(z.read(rgb["file"]))) as image:
                    red, green, blue = np.array(image.convert("RGB"), dtype=float).transpose(2, 0, 1)
                cyan = (blue > 70) & (green > 1.45 * red) & (blue > 1.6 * red)
                if cyan.mean() > 0.0025:
                    a, b = [m.mean() for m in np.hsplit(cyan, 2)]
                    choices["site_rule"] = "left" if (a > b) == (pair["load"] == 0) else "right"
                else:
                    orange = (red > 110) & (red > 1.65 * green) & (green > 1.5 * blue)
                    a, b = [m.mean() for m in np.hsplit(orange, 2)]
                    choices["site_rule"] = "right" if a >= b else "left"
                pair["choices"] = choices
            scored[block] = pairs
    return scored


def summary(rows, cfg):
    scores = {}
    for block, pairs in rows.items():
        by_group = defaultdict(list)
        stats = {}
        for arm in pairs[0]["choices"]:
            costs = [p["actions"][p["choices"][arm]]["bay_s"] for p in pairs]
            stats[arm] = dict(
                mean_s=mean(costs),
                correct=sum(
                    v == min(a["bay_s"] for a in p["actions"].values()) for p, v in zip(pairs, costs)
                ),
            )
        changes = 0
        for p in pairs:
            base, child = (p["choices"][a] for a in ("v1", "v3"))
            changes += base != child
            by_group[p["group"]].append(p["actions"][base]["bay_s"] - p["actions"][child]["bay_s"])
        rng = np.random.default_rng(cfg["seed"])
        strata = defaultdict(set)
        for p in pairs:
            strata[p["deck_side"] or p["marker_side"]].add(p["group"])
        groups = len(by_group)
        samples = (
            sum(
                rng.choice(
                    [mean(by_group[g]) for g in sorted(names)],
                    (cfg["bootstrap_draws"], len(names)),
                    replace=True,
                ).sum(1)
                for names in strata.values()
            )
            / groups
        )
        scores[block] = dict(
            pairs=len(pairs),
            groups=groups,
            models=stats,
            changed=changes,
            gain_s=mean(mean(v) for v in by_group.values()),
            ci95_s=np.quantile(samples, [0.025, 0.975]).tolist(),
        )
    later = scores["later"]
    legacy = scores["legacy"]
    checks = dict(
        gain=later["gain_s"] >= cfg["minimum_mean_gain_s"],
        positive_interval=later["ci95_s"][0] > 0,
        legacy_regression=legacy["gain_s"] >= -cfg["maximum_mean_legacy_regression_s"],
    )
    return dict(blocks=scores, checks=checks, passes_paired_gates=all(checks.values()))

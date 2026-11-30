"""Fine-tune the final ResNet block from the registered v1 and fit matched comparison models."""
from collections import defaultdict
import copy
import json
import math
import zipfile

import torch
from torch import nn

from model import MissionModel, SCALE, TARGET, TASKS, preprocess
from train import sha, state_digest


def pack(model, bundle, *, anchored=False):
    """Cache only frozen-prefix activations. Final-block outputs remain differentiable during fine-tuning."""
    result = {}
    with zipfile.ZipFile(bundle) as z, torch.no_grad():
        rows = [json.loads(line) for line in z.read("examples.jsonl").splitlines()]
        pairs = [json.loads(line) for line in z.read("pairs.jsonl").splitlines()]
        anchors = {
            r["metadata"]["pair"]: r["inputs"]
            for r in rows
            if r["metadata"]["task"] == "bay" and r["inputs"]["candidate_waypoints_xy_m"][0][1] > 0
        }
        prefix = nn.Sequential(*list(model.encoder.children())[:-3]).eval()
        for task in TASKS:
            items = [r for r in rows if r["metadata"]["task"] == task]
            maps, vectors = [], []
            for start in range(0, len(items), 12):
                images, features = [], []
                for row in items[start : start + 12]:
                    obs = row["inputs"]
                    if anchored and task == "bay":
                        obs = dict(
                            anchors[row["metadata"]["pair"]],
                            candidate_waypoints_xy_m=obs["candidate_waypoints_xy_m"],
                        )
                    x, state = preprocess(task, obs, z.read)
                    images.append(x)
                    features.append(state)
                batch = torch.stack(images)
                activation = prefix(batch.flatten(0, 1))
                maps.append(activation.reshape(*batch.shape[:2], *activation.shape[1:]))
                vectors.append(torch.stack(features))
            result[task] = (
                torch.cat(maps),
                torch.cat(vectors),
                torch.tensor([r["target"][TARGET[task]] for r in items]),
                items,
            )
    return result, pairs


def embedding(model, maps):
    batch, views = maps.shape[:2]
    x = model.encoder.layer4(maps.flatten(0, 1))
    x = model.encoder.avgpool(x).flatten(1)
    return x.reshape(batch, 2, views // 2, 512).mean(1).reshape(batch, -1)


def estimate(model, arm, task, visual, state):
    if arm == "telemetry":
        visual = model.heads[task].center[: visual.shape[1]].expand_as(visual)
        if task == "bay":
            state = state.clone()
            state[:, -3:] = model.heads[task].center[-3:]  # Depth measurements come from the camera.
    elif arm == "vision":
        state = state.clone()
        n = state.shape[1] - 3 if task == "bay" else state.shape[1]
        state[:, :n] = model.heads[task].center[-state.shape[1] :][:n]
    return model.heads[task](torch.cat((visual, state), dim=1)) * SCALE[task]


def predictions(model, arm, data):
    pred = {}
    with torch.no_grad():
        for task, (maps, states, targets, rows) in data.items():
            vals = []
            for start in range(0, len(rows), 12):
                sl = slice(start, start + 12)
                vals.extend(
                    estimate(model, arm, task, embedding(model, maps[sl]), states[sl]).clamp_min(0).tolist()
                )
            pred[task] = [
                dict(
                    pair=r["metadata"]["pair"],
                    group=r["metadata"]["group"],
                    candidate=(
                        "direct"
                        if task == "aisle"
                        else "left"
                        if r["inputs"]["candidate_waypoints_xy_m"][0][1] > 0
                        else "right"
                    ),
                    predicted_s=v,
                    actual_s=y,
                )
                for r, v, y in zip(rows, vals, targets.tolist())
            ]
    return pred


def merged(a, b, task):
    return tuple(torch.cat([a[task][i], b[task][i]]) for i in range(3))


def hashes(model):
    return dict(
        prefix=state_digest(nn.Sequential(*list(model.encoder.children())[:-3])),
        layer4=state_digest(model.encoder.layer4),
        **{t: state_digest(model.heads[t].regressor) for t in TASKS},
    )


def train_arm(parent, arm, early, adapt, validation, cfg):
    model = MissionModel().eval()
    model.load_state_dict(parent["state_dict"])
    model.requires_grad_(False)
    model.heads.requires_grad_(True)
    tune = arm in ("v2", "vision")
    model.encoder.layer4.requires_grad_(tune)
    before = hashes(model)
    params = [dict(params=model.heads.parameters(), lr=cfg["head_lr"])]
    if tune:
        params.append(dict(params=model.encoder.layer4.parameters(), lr=cfg["encoder_lr"]))
    opt = torch.optim.AdamW(params, weight_decay=cfg["weight_decay"])
    g = torch.Generator().manual_seed(cfg["seed"])
    blocks = {t: merged(early, adapt, t) for t in TASKS}
    if not tune:
        with torch.no_grad():
            blocks = {
                t: (torch.cat([embedding(model, x) for x in a.split(12)]), s, y)
                for t, (a, s, y) in blocks.items()
            }
    best = None
    history = []
    for epoch in range(1, max(cfg["epochs"]) + 1):
        for t, (a, s, y) in blocks.items():
            for idx in torch.randperm(len(y), generator=g).split(cfg["batch_size"]):
                x = embedding(model, a[idx]) if tune else a[idx]
                scaled = estimate(model, arm, t, x, s[idx]) / SCALE[t]
                loss = nn.functional.smooth_l1_loss(scaled, y[idx] / SCALE[t], beta=0.15)
                opt.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(model.parameters(), 4.0)
                opt.step()
        if epoch in cfg["epochs"]:
            p = predictions(model, arm, validation)
            errors = {t: sum(abs(r["actual_s"] - r["predicted_s"]) for r in p[t]) / len(p[t]) for t in TASKS}
            score = sum(errors[t] / SCALE[t] for t in TASKS) / 2
            history.append(dict(epoch=epoch, validation_mae_s=errors, score=score))
            if best is None or score < best[0]:
                best = (score, epoch, copy.deepcopy(model.state_dict()))
    model.load_state_dict(best[2])
    after = hashes(model)
    if (
        before["prefix"] != after["prefix"]
        or (before["layer4"] != after["layer4"]) != tune
        or any(before[t] == after[t] for t in TASKS)
    ):
        raise ValueError("Unexpected trained/frozen tensors")
    return model, dict(selected_epoch=best[1], history=history, before=before, after=after)


def fit_all(checkpoint, bundles, cfg, out):
    if sha(checkpoint) != cfg["parent_sha256"]:
        raise ValueError("Incorrect parent checkpoint")
    torch.manual_seed(cfg["seed"])
    parent = torch.load(checkpoint, map_location="cpu", weights_only=True)
    m = MissionModel().eval()
    m.load_state_dict(parent["state_dict"])
    data = {b: pack(m, bundles[b])[0] for b in (*cfg["fit_blocks"], cfg["selection_block"])}
    report = dict(
        parent_sha256=sha(checkpoint),
        parent_tensors=hashes(m),
        counts={b: {t: len(x[3]) for t, x in d.items()} for b, d in data.items()},
        arms={},
    )
    for arm in cfg["arms"]:
        model, metrics = train_arm(
            parent, arm, data["early_train"], data["adapt_train"], data["adapt_validation"], cfg
        )
        if metrics["before"] != report["parent_tensors"]:
            raise ValueError("Child did not start from parent")
        torch.save(
            dict(
                format="warehouse-v2-candidate",
                arm=arm,
                parent_sha256=sha(checkpoint),
                state_dict=model.state_dict(),
                physics=parent["physics"],
            ),
            out / f"{arm}-candidate.pt",
        )
        report["arms"][arm] = metrics
        print(arm, "selected epoch", metrics["selected_epoch"], flush=True)
    (out / "fit-v2.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")


def calibrate_all(paths, bundle, out):
    m = MissionModel().eval()
    reference = torch.load(paths["v2"], map_location="cpu", weights_only=True)
    m.load_state_dict(reference["state_dict"])
    data, _ = pack(m, bundle)
    report = {}
    for arm, path in paths.items():
        saved = torch.load(path, map_location="cpu", weights_only=True)
        m.load_state_dict(saved["state_dict"])
        bounds = {}
        for task, rows in predictions(m, arm, data).items():
            residuals = defaultdict(list)
            for r in rows:
                residuals[r["group"]].append(r["actual_s"] - r["predicted_s"])
            maxima = sorted(max(0.0, max(rr)) for rr in residuals.values())
            n = len(maxima)
            rank = math.ceil(0.95 * (n + 1))
            if rank > n:
                raise ValueError("Insufficient calibration groups")
            bounds[task] = dict(groups=n, rank=rank, upper_offset_s=maxima[rank - 1], nominal=0.95)
        saved.update(bounds=bounds, format="warehouse-v2")
        torch.save(saved, out / f"{arm}.pt")
        report[arm] = bounds
    (out / "bounds-v2.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")

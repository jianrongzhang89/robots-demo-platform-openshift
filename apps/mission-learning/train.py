"""Fit the two v1 heads, select on early validation, then calibrate on complete independent groups."""
from collections import defaultdict
import copy
import hashlib
import json
import math
from pathlib import Path
from statistics import mean, median

import torch
from torch import nn

from model import MissionModel, SCALE, TASKS, WEIGHTS_SHA, load_features


def sha(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def state_digest(module):
    digest = hashlib.sha256()
    for name, tensor in sorted(module.state_dict().items()):
        digest.update(name.encode())
        digest.update(tensor.detach().contiguous().cpu().numpy().tobytes())
    return digest.hexdigest()


def predict(model, task, batch):
    x, y, rows = batch
    with torch.no_grad():
        values = (model.heads[task](x) * SCALE[task]).clamp_min(0.0).tolist()
    return [
        dict(
            pair=row["metadata"]["pair"],
            group=row["metadata"]["group"],
            # Candidate side is derived from the known map, independently of the outcome.
            candidate=("left" if row["inputs"]["candidate_waypoints_xy_m"][0][1] > 0 else "right")
            if task == "bay"
            else "direct",
            predicted_s=p,
            actual_s=t,
        )
        for row, p, t in zip(rows, values, y.tolist())
    ]


def physics(pairs):
    result = {}
    for payload in sorted({r["payload_kg"] for r in pairs if r["task"] == "aisle"}):
        routes = [r for r in pairs if r["task"] == "aisle" and r["payload_kg"] == payload]
        result[str(payload)] = dict(
            direct_clear_wh=mean(r["modeled_wh"]["direct"] for r in routes if r["direct_wait_s"] == 0),
            bypass_wh=mean(r["modeled_wh"]["bypass"] for r in routes),
            idle_w=median(r["observed_idle_w"] for r in routes if r["observed_idle_w"] is not None),
        )
    return result


def evaluate(model, data, pairs, base):
    result, predictions = {}, {}
    for task in TASKS:
        rows = predict(model, task, data[task])
        predictions[task] = rows
        by_pair = defaultdict(dict)
        for r in rows:
            by_pair[r["pair"]][r["candidate"]] = r["predicted_s"]
        regrets, decisive = [], []
        for p in (p for p in pairs if p["task"] == task):
            scores = by_pair[p["pair"]]
            if task == "aisle":
                ref = base[str(p["payload_kg"])]
                chosen = (
                    "direct"
                    if ref["direct_clear_wh"] + ref["idle_w"] * scores["direct"] / 3600 <= ref["bypass_wh"]
                    else "bypass"
                )
                outcomes, margin = p["modeled_wh"], 0.01
            else:
                chosen = min(("left", "right"), key=scores.get)
                outcomes, margin = p["bay_s"], 1.0
            excess = outcomes[chosen] - min(outcomes.values())
            regrets.append(excess)
            if max(outcomes.values()) - min(outcomes.values()) > margin:
                decisive.append(excess == 0.0)
        result[task] = dict(
            examples=len(rows),
            groups=len({r["group"] for r in rows}),
            pairs=len(regrets),
            prediction_mae_s=mean(abs(r["predicted_s"] - r["actual_s"]) for r in rows),
            decision_regret=mean(regrets),
            regret_unit="modeled Wh" if task == "aisle" else "seconds",
            correct_decisive_choices=sum(decisive),
            decisive_pairs=len(decisive),
        )
    return result, predictions


def fit_heads(model, train, valid):
    epochs = {}
    for task in TASKS:
        x, y, _ = train[task]
        vx, vy, _ = valid[task]
        head = model.heads[task]
        head.center.copy_(x.mean(0))
        head.spread.copy_(x.std(0, unbiased=False).clamp_min(0.12))
        optim = torch.optim.AdamW(head.parameters(), lr=0.0015, weight_decay=0.02)
        best_error, best_state = math.inf, None
        for epoch in range(1, 151):
            optim.zero_grad()
            estimate = head(x)
            loss = nn.functional.smooth_l1_loss(estimate, y / SCALE[task], beta=0.15)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(head.parameters(), 4.0)
            optim.step()
            if epoch % 5 == 0:
                with torch.no_grad():
                    error = ((head(vx) * SCALE[task]).clamp_min(0.0) - vy).abs().mean().item()
                if error < best_error:
                    best_error, best_state, epochs[task] = error, copy.deepcopy(head.state_dict()), epoch
        head.load_state_dict(best_state)
    return epochs


def fit(weights, train_zip, valid_zip, output, device="cpu"):
    if sha(weights) != WEIGHTS_SHA:
        raise ValueError("Unexpected pretrained ResNet-18 weights")
    torch.manual_seed(1701)
    model = MissionModel()
    weights_dict = torch.load(weights, map_location="cpu", weights_only=True)
    model.encoder.load_state_dict(
        {k: v for k, v in weights_dict.items() if not k.startswith("fc.")}, strict=True
    )
    model.to(device)
    model.encoder.requires_grad_(False).eval()
    before = state_digest(model.encoder)
    heads_before = state_digest(model.heads)
    weights_before = {name: state_digest(head.regressor) for name, head in model.heads.items()}
    train, pairs = load_features(model, train_zip)
    valid, val_pairs = load_features(model, valid_zip)
    epochs = fit_heads(model, train, valid)
    weights_after = {name: state_digest(head.regressor) for name, head in model.heads.items()}
    if state_digest(model.encoder) != before or any(weights_before[t] == weights_after[t] for t in TASKS):
        raise RuntimeError("Unexpected model weight changes")
    base = physics(pairs)
    metrics, predictions = evaluate(model, valid, val_pairs, base)
    torch.save(
        dict(format="warehouse-v1", state_dict=model.state_dict(), physics=base), output / "candidate.pt"
    )
    report = dict(
        encoder="ResNet-18 ImageNet1K V1",
        pretrained_sha256=WEIGHTS_SHA,
        encoder_before_sha256=before,
        encoder_after_sha256=state_digest(model.encoder),
        heads_before_sha256=heads_before,
        regressor_before_sha256=weights_before,
        regressor_after_sha256=weights_after,
        heads_after_sha256=state_digest(model.heads),
        seed=1701,
        selected_epochs=epochs,
        train_examples={t: len(train[t][2]) for t in TASKS},
        validation=metrics,
        physics=base,
        torch_version=str(torch.__version__),
    )
    (output / "fit.json").write_text(json.dumps(report, indent=2) + "\n")
    (output / "validation-predictions.json").write_text(json.dumps(predictions, indent=2) + "\n")


def calibrate(candidate, bundle, output):
    saved = torch.load(candidate, weights_only=True, map_location="cpu")
    model = MissionModel()
    model.load_state_dict(saved["state_dict"])
    model.eval()
    data, pairs = load_features(model, bundle)
    metrics, predictions = evaluate(model, data, pairs, saved["physics"])
    bounds = {}
    for task, rows in predictions.items():
        errors = defaultdict(list)
        for r in rows:
            errors[r["group"]].append(r["actual_s"] - r["predicted_s"])
        maxima = sorted(max(0.0, max(vals)) for vals in errors.values())
        rank = math.ceil(0.95 * (len(maxima) + 1))
        if rank > len(maxima):
            raise ValueError("Too few calibration groups for a finite one-sided 95% bound")
        bounds[task] = dict(upper_offset_s=maxima[rank - 1], groups=len(maxima), rank=rank, nominal=0.95)
    saved["bounds"] = bounds
    torch.save(saved, output / "v1.pt")
    (output / "calibration.json").write_text(
        json.dumps(dict(bounds=bounds, metrics=metrics), indent=2) + "\n"
    )
    (output / "calibration-predictions.json").write_text(json.dumps(predictions, indent=2) + "\n")

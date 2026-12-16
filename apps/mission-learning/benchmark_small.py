"""Time the warehouse training paths on staged, identical bundles. Run one device at a time."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import hashlib
import math
import json
from pathlib import Path
import platform
from statistics import mean
from time import perf_counter
from unittest.mock import patch
import zipfile

import torch

import deck_model
import model
import train


def synchronize(device):
    if device.type == "cuda":
        torch.cuda.synchronize(device)


def measure(totals, key, function):
    def timed(*args, **kwargs):
        start = perf_counter()
        result = function(*args, **kwargs)
        totals[key] += perf_counter() - start
        return result
    return timed


def instrument(stack, device, times):
    """Time CPU preprocessing and synchronized phase boundaries. Use device events for CUDA encoding."""
    def phase(key, function):
        def timed(*args, **kwargs):
            synchronize(device)
            start = perf_counter()
            result = function(*args, **kwargs)
            synchronize(device)
            times[key] += perf_counter() - start
            return result
        return timed

    events = []
    features = model.MissionModel.features

    def encode(network, images, state):
        if images.device.type != device.type or next(network.parameters()).device.type != device.type:
            raise ValueError("Encoder or batch is on the wrong device")
        if device.type == "cpu":
            return measure(times, "encoder_s", features)(network, images, state)
        start, end = torch.cuda.Event(enable_timing=True), torch.cuda.Event(enable_timing=True)
        start.record()
        result = features(network, images, state)
        end.record()
        events.append((start, end))
        return result

    for module in (model, deck_model):
        stack.enter_context(patch.object(module, "preprocess", measure(times, "preprocessing_s", module.preprocess)))
    stack.enter_context(patch.object(model.MissionModel, "features", encode))
    for module, name, key in ((train, "load_features", "feature_phase_s"),
                              (deck_model, "features", "feature_phase_s"),
                              (train, "fit_heads", "head_fit_s"), (deck_model, "fit_head", "head_fit_s")):
        stack.enter_context(patch.object(module, name, phase(key, getattr(module, name))))
    return events


def fit_deck(data, workload, device, out, protocol):
    if train.sha(data / "parent.pt") != protocol["parent_sha256"]:
        raise ValueError("Wrong parent checkpoint")
    saved = torch.load(data / "parent.pt", map_location="cpu", weights_only=True)
    net = model.MissionModel().eval().to(device)
    net.load_state_dict(saved["state_dict"])
    extra_bundle = "large_train.zip" if workload == "large" else workload + ".zip"
    valid_bundle = "large_validation.zip" if workload == "large" else "validation.zip"
    early, original, extra, valid = [
        deck_model.features(net, data / name)
        for name in ("early_train.zip", "train.zip", extra_bundle, valid_bundle)
    ]
    additional = (torch.cat((original[0], extra[0])), torch.cat((original[1], extra[1])), original[2] + extra[2])
    head, record = deck_model.fit_head(net, "v3", early, additional, valid, protocol)
    if next(head.parameters()).device.type != device.type:
        raise ValueError("Head was trained on the wrong device")
    net.heads["bay"] = head
    torch.save({"state_dict": net.state_dict()}, out / "candidate.pt")
    return dict(examples=len(early[2]) + len(additional[2]), selected_epoch=record["selected_epoch"],
                validation_mae_s=min(h["validation_mae_s"] for h in record["history"]))


def held_out(data, workload, device, checkpoint):
    saved = torch.load(checkpoint, weights_only=True, map_location="cpu")
    net = model.MissionModel().eval().to(device)
    net.load_state_dict(saved["state_dict"])
    if workload == "v1":
        observations, pairs = model.load_features(net, data / "early_calibration.zip")
        return train.evaluate(net, observations, pairs, saved["physics"])[0]
    result = {}
    if workload == "large":
        started = perf_counter()
        calibration = deck_model.features(net, data / "large_calibration.zip")
        estimates = deck_model.forecast(net.heads["bay"], calibration, "v3")
        residuals = defaultdict(list)
        for row, target, estimate in zip(calibration[2], calibration[1].tolist(), estimates):
            residuals[row["metadata"]["group"]].append(target - estimate)
        groups = len(residuals)
        rank = math.ceil(0.95 * (groups + 1))
        if rank > groups:
            raise ValueError("Large calibration split is too small for a finite 95% bound")
        upper = sorted(max(0.0, max(values)) for values in residuals.values())[rank - 1]
        synchronize(device)
        result["calibration"] = dict(
            groups=groups,
            rank=rank,
            upper_offset_s=upper,
            elapsed_s=perf_counter() - started,
        )
    for block in ("later", "legacy"):
        bundle = data / (block + ".zip")
        batch = deck_model.features(net, bundle)
        preds = deck_model.forecast(net.heads["bay"], batch, "v3")
        by_pair = defaultdict(dict)
        for row, value in zip(batch[2], preds):
            m = row["metadata"]
            by_pair[m["pair"]][m["side"]] = value
        with zipfile.ZipFile(bundle) as z:
            pairs = list(map(json.loads, z.read("pairs.jsonl").splitlines()))
        regrets = []
        for pair in pairs:
            forecast = by_pair[pair["pair"]]
            side = min(("left", "right"), key=forecast.get)
            costs = {k: v["bay_s"] for k, v in pair["actions"].items()}
            regrets.append(costs[side] - min(costs.values()))
        result[block] = dict(pairs=len(regrets), correct=sum(r == 0 for r in regrets),
                             mean_excess_s=mean(regrets), mae_s=mean(abs(a-b) for a,b in zip(preds,batch[1].tolist())))
    return result


def main(args):
    device = torch.device(args.device)
    if (device.type == "cuda") != torch.cuda.is_available():
        raise ValueError("Use CUDA_VISIBLE_DEVICES to isolate the requested device")
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    torch.backends.cudnn.benchmark = False
    args.output.mkdir(parents=True, exist_ok=False)
    cfg = json.loads(args.protocol.read_text())
    hardware = dict(cpu=next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                              if line.startswith("model name")), platform.machine()),
                    gpu=torch.cuda.get_device_name() if device.type == "cuda" else None,
                    torch=str(torch.__version__), cuda=torch.version.cuda, threads=torch.get_num_threads())
    report = dict(
        device=args.device,
        hardware=hardware,
        workload=args.workload,
        source_sha256={
            name: hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
            for name in ("benchmark_small.py", "train.py", "model.py", "deck_model.py")
        },
        protocol_sha256=hashlib.sha256(args.protocol.read_bytes()).hexdigest(),
        input_sha256={
            path.name: train.sha(path)
            for path in sorted(args.data.glob("*.zip"))
            if path.name in {
                "early_train.zip",
                "early_validation.zip",
                "early_calibration.zip",
                "train.zip",
                "large_train.zip",
                "large_validation.zip",
                "large_calibration.zip",
                "later.zip",
                "legacy.zip",
            }
        },
        repetitions=[],
    )
    for i in range(4):
        times = defaultdict(float)
        torch.manual_seed(1701)
        with ExitStack() as stack:
            events = instrument(stack, device, times)
            synchronize(device)
            start = perf_counter()
            if args.workload == "v1":
                train.fit(args.data / "resnet18.pth", args.data / "early_train.zip", args.data / "early_validation.zip",
                          args.output, device=device)
                info = json.loads((args.output / "fit.json").read_text())
                quality = {k: info[k] for k in ("train_examples", "validation", "selected_epochs")}
            else:
                quality = fit_deck(args.data, args.workload, device, args.output, cfg)
            synchronize(device)
            times["wall_s"] = perf_counter() - start
            if events:
                times["encoder_s"] = sum(s.elapsed_time(e) for s, e in events) / 1000
        record = dict(iteration=i, **times, fit=quality)
        if i:
            report["repetitions"].append(record)
        else:
            report["warmup"] = record
        print(args.device, args.workload, i, round(times["wall_s"], 3), flush=True)
    report["held_out"] = held_out(args.data, args.workload, device, args.output / "candidate.pt")
    (args.output / "timings.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("device", choices=("cpu", "cuda"))
    p.add_argument("workload", choices=("v1", "nominal", "augmented", "varied", "large"))
    for field in ("data", "protocol", "output"):
        p.add_argument(field, type=Path)
    main(p.parse_args())

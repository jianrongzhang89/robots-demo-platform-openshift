"""Warehouse v1 multimodal regressors. All features come from decision-time observations."""
import io
import json
import zipfile

import numpy as np
from PIL import Image
import torch
from torch import nn
from torchvision.models import resnet18


TASKS = ("aisle", "bay")
TARGET = {"aisle": "direct_wait_s", "bay": "extra_bay_s"}
SCALE = {"aisle": 60.0, "bay": 30.0}
FEATURES = {"aisle": 2 * 512 + 7, "bay": 512 + 8}
WEIGHTS_SHA = "f37072fd47e89c5e827621c5baffa7500819f7896bbacec160b1a16c560e07ec"


def project(frame, calibration, point):
    camera = np.linalg.solve(frame["world_T_optical"], [*point, 1.0])[:3]
    if camera[2] <= 0:
        raise ValueError("Candidate is behind the camera")
    pixel = np.asarray(calibration["K"]).reshape(3, 3) @ camera
    return pixel[:2] / pixel[2]


def box_at(image, uv, width):
    x, y = np.rint(uv).astype(int)
    left = int(np.clip(x - width // 2, 0, image.width - width))
    top = int(np.clip(y - width // 2, 0, image.height - width))
    return left, top, left + width, top + width


def preprocess(task, inputs, read_frame):
    """Two synchronized exposures per request. Return RGB crops, geometry and physical telemetry."""
    state = inputs["telemetry"]
    rgb_key = "fixed" if task == "aisle" else "rgb"
    views = [f for f in inputs["frames"] if f["stream"] == rgb_key]
    depth = {f["t"]: f for f in inputs["frames"] if f["stream"] == "depth"}
    if len(views) < 2 or any(f["t"] > inputs["cutoff_s"] for f in inputs["frames"]):
        raise ValueError("Missing or post-decision observations")
    numeric = [state["payload_kg"] / 0.5, state["speed_mps"] / 0.1, state["soc_fraction"]]
    if task == "aisle":
        centers = [(c["crossing_x_m"], 0.0, 0.25) for c in state["crossings"]]
        for c in state["crossings"]:
            numeric.extend((float(c["occupied"]), min(c["seconds_in_state"], 120.0) / 60.0))
        size = 58
    else:
        x, y = np.mean(inputs["candidate_waypoints_xy_m"], axis=0)
        centers = [(x, y, 0.20)]
        numeric.extend((float(y), x - state["x_m"]))
        size = 126
    crops, ranges = [], []
    for f in (views[0], views[-1]):
        image = Image.open(io.BytesIO(read_frame(f["file"]))).convert("RGB")
        for center in centers:
            box = box_at(image, project(f, inputs["calibration"], center), size)
            crop = image.crop(box).resize((128, 128), Image.Resampling.BILINEAR)
            crops.append(np.asarray(crop, dtype=np.float32) / 255.0)
            if task == "bay":
                array = np.load(io.BytesIO(read_frame(depth[f["t"]]["file"])), allow_pickle=False)
                patch = array[box[1] : box[3], box[0] : box[2]]
                valid = patch[np.isfinite(patch) & (patch > 0)]
                quantiles = np.quantile(valid, [0.1, 0.5]) if valid.size else [5.0, 5.0]
                ranges.append([*np.clip(np.asarray(quantiles) / 5.0, 0, 1), valid.size / patch.size])
    if ranges:
        numeric.extend(np.mean(ranges, axis=0))
    images = torch.from_numpy(np.stack(crops)).permute(0, 3, 1, 2)
    images = (images - torch.tensor([0.485, 0.456, 0.406])[None, :, None, None]) / torch.tensor(
        [0.229, 0.224, 0.225]
    )[None, :, None, None]
    return images, torch.tensor(numeric, dtype=torch.float32)


class Head(nn.Module):
    def __init__(self, size):
        super().__init__()
        self.register_buffer("center", torch.zeros(size))
        self.register_buffer("spread", torch.ones(size))
        self.regressor = nn.Sequential(nn.Linear(size, 24), nn.ReLU(), nn.Linear(24, 1))

    def forward(self, features):
        return self.regressor((features - self.center) / self.spread).squeeze(-1)


class MissionModel(nn.Module):
    def __init__(self):
        super().__init__()
        self.encoder = resnet18(weights=None)
        self.encoder.fc = nn.Identity()
        self.heads = nn.ModuleDict({t: Head(FEATURES[t]) for t in TASKS})

    def features(self, images, telemetry):
        batch, crops = images.shape[:2]
        embedded = self.encoder(images.flatten(0, 1))
        pooled = embedded.reshape(batch, 2, crops // 2, 512).mean(dim=1).reshape(batch, -1)
        return torch.cat((pooled, telemetry), dim=1)

    def forward(self, task, images, telemetry):
        return (self.heads[task](self.features(images, telemetry)) * SCALE[task]).clamp_min(0.0)


def load_features(model, bundle):
    """Cache fixed-encoder features per split. Read raw pixels via the same path used for inference."""
    device = next(model.parameters()).device
    with zipfile.ZipFile(bundle) as z:
        rows = [json.loads(s) for s in z.read("examples.jsonl").splitlines()]
        pairs = [json.loads(s) for s in z.read("pairs.jsonl").splitlines()]
        data = {}
        with torch.no_grad():
            for task in TASKS:
                subset = [r for r in rows if r["metadata"]["task"] == task]
                features = []
                for i in range(0, len(subset), 8):
                    batch = [preprocess(task, r["inputs"], z.read) for r in subset[i : i + 8]]
                    images, numeric = map(torch.stack, zip(*batch))
                    features.append(model.features(images.to(device), numeric.to(device)))
                targets = torch.tensor([r["target"][TARGET[task]] for r in subset], dtype=torch.float32, device=device)
                data[task] = (torch.cat(features), targets, subset)
    return data, pairs

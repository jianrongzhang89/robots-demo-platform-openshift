"""Serve the immutable warehouse checkpoint using the training-time image and telemetry transforms."""
import argparse
import base64
import gzip
import hashlib
import io
import json
import math
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

MODEL_DIR = Path("/mnt/mission")
CONFIG = Path(__file__).parent
MODEL = "warehouse-mission-v1"
LIMIT = 6 * 1024 * 1024


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def restore(identity):
    import boto3

    bucket, key = identity["uri"].removeprefix("s3://").split("/", 1)
    store = boto3.client("s3", endpoint_url="http://minio-mission.warehouse-energy.svc:9000",
                         region_name="us-east-1")
    local = MODEL_DIR / "download.pt"
    store.download_file(bucket, key, str(local))
    if digest(local) != identity["model_sha256"]:
        raise ValueError("Checkpoint digest mismatch")
    local.replace(MODEL_DIR / "v1.pt")


def serve(identity):
    import torch
    from model import MissionModel, preprocess

    if digest(MODEL_DIR / "v1.pt") != identity["model_sha256"] or digest(CONFIG / "model.py") != identity["preprocessing_sha256"]:
        raise ValueError("Serving files differ from release")
    torch.set_num_threads(2)
    saved = torch.load(MODEL_DIR / "v1.pt", weights_only=True, map_location="cpu")
    model = MissionModel().eval()
    model.load_state_dict(saved["state_dict"])

    class Handler(BaseHTTPRequestHandler):
        def reply(self, code, value):
            data = json.dumps(value, allow_nan=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self.reply(200 if self.path in ("/ready", "/live") else 404, identity)

        def do_POST(self):
            if self.path != "/v1/models/" + MODEL + ":predict":
                self.reply(404, {})
                return
            try:
                size = int(self.headers["Content-Length"])
                if not 0 < size <= LIMIT:
                    raise ValueError("Invalid request size")
                with gzip.GzipFile(fileobj=io.BytesIO(self.rfile.read(size))) as zipped:
                    raw = zipped.read(LIMIT + 1)
                if len(raw) > LIMIT:
                    raise ValueError("Expanded request too large")
                req = json.loads(raw)
                task, obs = req["task"], req["observation"]
                candidates = req["candidates"]
                names = ("direct",) if task == "aisle" else ("left","right")
                if task not in ("aisle","bay") or set(candidates) != set(names):
                    raise ValueError("Invalid candidates")
                frames = {k:base64.b64decode(v,validate=True) for k,v in req["pixels"].items()}
                results = {}
                with torch.inference_mode():
                    for name in names:
                        x, state = preprocess(task, dict(obs, **candidates[name]), frames.__getitem__)
                        seconds = model(task, x[None], state[None]).item()
                        if not math.isfinite(seconds):
                            raise ValueError("Nonfinite prediction")
                        results[name] = dict(seconds=seconds, upper_s=seconds+saved["bounds"][task]["upper_offset_s"])
                self.reply(200, dict(identity=identity, request_id=req["request_id"], cutoff_s=obs["cutoff_s"],
                                     predictions=results))
            except (ValueError, KeyError, TypeError, OSError, IndexError, EOFError, RuntimeError) as exc:
                self.reply(400, {"error": str(exc)[:200]})

    HTTPServer(("0.0.0.0", 8080), Handler).serve_forever()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("command", choices=["restore","serve"])
    args = p.parse_args()
    identity = json.loads((CONFIG/"identity.json").read_text())
    (restore if args.command=="restore" else serve)(identity)

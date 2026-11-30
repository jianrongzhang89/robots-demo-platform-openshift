"""Independent train and evaluation entry points for the transfer-deck OpenShift AI pipeline."""
import json
from pathlib import Path
import sys
import tempfile
import zipfile
import boto3
import torch
from deck_model import ARMS, evaluate, fit, summary
from pipeline_task import BUCKET, ENDPOINT, fetch, upload
from train import sha

BASE = "mission-learning/transfer-deck"


def execute(phase, manifest_sha, run, code, image, work):
    store = boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1")
    cfg_file = Path(__file__).with_name("protocol.json")
    cfg = json.loads(cfg_file.read_text())
    manifest = fetch(
        store,
        dict(key=f"{BASE}/manifests/{manifest_sha}/manifest.json", sha256=manifest_sha),
        work / "manifest.json",
    )
    m = json.loads(manifest.read_text())
    expected = ("train", "validation", "calibration") if phase == "adapt" else ("later", "legacy")
    if (
        m["phase"] != phase
        or set(m["blocks"]) != set(expected)
        or sha(cfg_file) != m["protocol_sha256"]
        or m["parent"]["sha256"] != cfg["parent_sha256"]
    ):
        raise ValueError("Manifest differs from frozen experiment")
    bundles = {}
    for b in expected:
        bundles[b] = fetch(store, m["blocks"][b], work / (b + ".zip"))
        start, n = cfg["blocks"][b]
        with zipfile.ZipFile(bundles[b]) as z:
            rows = list(map(json.loads, z.read("examples.jsonl").splitlines()))
        found = {(r["metadata"]["group"], r["metadata"]["payload_kg"], r["metadata"]["side"]) for r in rows}
        targets = {
            (f"bay-{i}", p, s)
            for i in range(start, start + n)
            for p in cfg["payloads_kg"]
            for s in ("left", "right")
        }
        if found != targets or len(rows) != len(targets) or any(r["metadata"]["block"] != b for r in rows):
            raise ValueError("Incomplete or incorrect group assignment")
    parent = fetch(store, m["parent"], work / "parent.pt")
    if phase == "adapt":
        bundles["early"] = fetch(store, m["early"], work / "early.zip")
        fit(parent, bundles, cfg, work)
        names = ["fit.json", *(a + ".pt" for a in ARMS)]
    else:
        checkpoints = {a: fetch(store, m["candidates"][a], work / (a + ".pt")) for a in ARMS}
        rows = evaluate(parent, checkpoints, bundles, cfg)
        (work / "decisions.jsonl").write_text(
            "".join(
                json.dumps(dict(block=b, **r), allow_nan=False) + "\n" for b, lst in rows.items() for r in lst
            )
        )
        (work / "scorecard.json").write_text(json.dumps(summary(rows, cfg), indent=2, allow_nan=False) + "\n")
        names = ["decisions.jsonl", "scorecard.json"]
    result = dict(
        pipeline_run=run,
        dataset_sha256=manifest_sha,
        code_sha256=code,
        image=image,
        parent_sha256=sha(parent),
        split_sha256=sha(cfg_file),
        files={n: upload(store, "transfer-deck/artifacts", work / n) for n in names},
    )
    store.put_object(
        Bucket=BUCKET, Key=f"{BASE}/runs/{run}/result.json", Body=json.dumps(result, indent=2).encode()
    )


if __name__ == "__main__":
    torch.set_num_threads(3)
    with tempfile.TemporaryDirectory() as d:
        execute(*sys.argv[1:], Path(d))

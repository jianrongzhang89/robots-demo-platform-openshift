"""OpenShift AI pipeline stages for validating, fitting, calibrating and registering v1."""
import argparse
import hashlib
import json
from pathlib import Path
import ssl
import tempfile
import urllib.parse
import urllib.request
import zipfile

import boto3
import torch

from model import WEIGHTS_SHA
from train import calibrate, fit, sha


BUCKET = "warehouse-missions"
PREFIX = "mission-learning"
ENDPOINT = "http://minio-mission.warehouse-energy.svc:9000"
REGISTRY = "https://warehouse-mission-registry.rhoai-model-registries.svc:8443/api/model_registry/v1alpha3"
BLOCKS = ("early_train", "early_validation", "early_calibration")


def encoded(value):
    return (json.dumps(value, indent=2, allow_nan=False) + "\n").encode()


def upload(store, directory, file):
    digest = sha(file)
    key = f"{PREFIX}/{directory}/{digest}/{file.name}"
    store.upload_file(str(file), BUCKET, key, ExtraArgs={"Metadata": {"sha256": digest}})
    return {"key": key, "sha256": digest, "uri": f"s3://{BUCKET}/{key}"}


def fetch(store, ref, path):
    store.download_file(BUCKET, ref["key"], str(path))
    if sha(path) != ref["sha256"]:
        raise ValueError("Downloaded object differs from its manifest: " + ref["key"])
    return path


def register(release):
    token = Path("/var/run/secrets/kubernetes.io/serviceaccount/token").read_text().strip()
    ctx = ssl.create_default_context(cafile="/var/run/secrets/kubernetes.io/serviceaccount/service-ca.crt")

    def api(path, body=None):
        req = urllib.request.Request(
            REGISTRY + path,
            data=encoded(body) if body else None,
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, context=ctx, timeout=30) as response:
            return json.load(response)

    def ensure(collection, detail, body):
        found = api(collection + "?" + urllib.parse.urlencode({"name": body["name"], "pageSize": 100}))
        matches = [it for it in found["items"] if it["name"] == body["name"]]
        if len(matches) > 1 or found.get("nextPageToken"):
            raise ValueError("Ambiguous registry name")
        item = matches[0] if matches else api(collection, body)
        stored = api(detail + "/" + item["id"])
        if any(stored.get(k) != v for k, v in body.items()):
            raise ValueError("Registry readback mismatch: " + detail)
        return item["id"]

    def props(values):
        return {k: {"metadataType": "MetadataStringValue", "string_value": v} for k, v in values.items()}

    model_id = ensure(
        "/registered_models",
        "/registered_models",
        dict(
            name="warehouse-mission-cost",
            description="Simulated crossing wait and bay traversal cost from robot camera and telemetry.",
        ),
    )
    ref = release["files"]["v1.pt"]
    vid = ensure(
        f"/registered_models/{model_id}/versions",
        "/model_versions",
        dict(
            name="v1-" + ref["sha256"][:12],
            registeredModelId=model_id,
            customProperties=props(
                {k: release[k] for k in ("dataset_sha256", "pipeline_run", "code_sha256", "image")}
            ),
        ),
    )
    aid = ensure(
        f"/model_versions/{vid}/artifacts",
        "/model_artifacts",
        dict(
            name="checkpoint-" + ref["sha256"][:12],
            artifactType="model-artifact",
            uri=ref["uri"],
            modelFormatName="PyTorch",
            modelFormatVersion="1",
            customProperties=props({"sha256": ref["sha256"]}),
        ),
    )
    return dict(model_id=model_id, version_id=vid, artifact_id=aid)


def execute(stage, store, dataset_sha, run, work, image, code_sha):
    base = f"{PREFIX}/runs/{run}"
    manifest_path = fetch(
        store,
        {"key": f"{PREFIX}/datasets/{dataset_sha}/dataset.json", "sha256": dataset_sha},
        work / "dataset.json",
    )
    manifest = json.loads(manifest_path.read_text())
    blocks = manifest["blocks"]

    def bundle(block):
        digest = blocks[block]["bundle_sha256"]
        return fetch(
            store, {"key": f"{PREFIX}/inputs/{digest}/inputs.zip", "sha256": digest}, work / (block + ".zip")
        )

    def put(name, value):
        store.put_object(
            Bucket=BUCKET, Key=f"{base}/{name}.json", Body=encoded(value), ContentType="application/json"
        )

    def get(name):
        return json.loads(store.get_object(Bucket=BUCKET, Key=f"{base}/{name}.json")["Body"].read())

    if stage == "validate":
        if set(blocks) != set(BLOCKS):
            raise ValueError("Unexpected v1 blocks")
        split_sha = manifest["split_sha256"]
        split_file = fetch(
            store,
            {"key": f"{PREFIX}/splits/{split_sha}/split.json", "sha256": split_sha},
            work / "split.json",
        )
        frozen = json.loads(split_file.read_text())["blocks"]
        seen = set()
        for block in BLOCKS:
            allocation = blocks[block]
            with zipfile.ZipFile(bundle(block)) as z:
                index = z.read("examples.jsonl")
                if (
                    hashlib.sha256(index).hexdigest() != allocation["index_sha256"]
                    or hashlib.sha256(z.read("pairs.jsonl")).hexdigest() != allocation["pairs_sha256"]
                ):
                    raise ValueError("Index digest mismatch")
                rows = [json.loads(line) for line in index.splitlines()]
                groups = {r["metadata"]["group"] for r in rows}
                signatures = {g["id"]: g["signature"] for g in frozen[block]}
                if (
                    groups != {g["id"] for g in frozen[block]}
                    or groups != set(allocation["groups"])
                    or seen & groups
                ):
                    raise ValueError("Invalid group allocation")
                seen.update(groups)
                for r in rows:
                    if r["metadata"]["signature"] != signatures[r["metadata"]["group"]]:
                        raise ValueError("Physical conditions differ from their frozen assignment")
                    if any(
                        f["file"] not in z.NameToInfo or f["t"] > r["inputs"]["cutoff_s"]
                        for f in r["inputs"]["frames"]
                    ):
                        raise ValueError("Invalid camera evidence")
        put("validation", dict(dataset_sha256=dataset_sha, groups=len(seen), accepted=manifest["accepted"]))
    elif stage == "fit":
        if get("validation")["dataset_sha256"] != dataset_sha:
            raise ValueError("Dataset was not validated")
        weights = fetch(
            store,
            {"key": f"{PREFIX}/weights/{WEIGHTS_SHA}/resnet18.pth", "sha256": WEIGHTS_SHA},
            work / "resnet18.pth",
        )
        fit(weights, bundle("early_train"), bundle("early_validation"), work)
        put(
            "candidate",
            {
                name: upload(store, "candidates", work / name)
                for name in ("candidate.pt", "fit.json", "validation-predictions.json")
            },
        )
    elif stage == "calibrate":
        candidate = get("candidate")
        path = fetch(store, candidate["candidate.pt"], work / "candidate.pt")
        calibrate(path, bundle("early_calibration"), work)
        files = {
            name: upload(store, "models", work / name)
            for name in ("v1.pt", "calibration.json", "calibration-predictions.json")
        }
        put(
            "release",
            dict(
                dataset_sha256=dataset_sha,
                split_sha256=manifest["split_sha256"],
                pipeline_run=run,
                image=image,
                code_sha256=code_sha,
                files=dict(candidate, **files),
            ),
        )
    elif stage == "register":
        put("registration", register(get("release")))
    else:
        raise ValueError("Unknown stage")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("stage", "dataset", "run", "image", "code"):
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    torch.set_num_threads(2)
    torch.set_num_interop_threads(1)
    with tempfile.TemporaryDirectory() as tmp:
        execute(
            args.stage,
            boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1"),
            args.dataset,
            args.run,
            Path(tmp),
            args.image,
            args.code,
        )
    print(args.stage, "complete", flush=True)

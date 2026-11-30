"""Validate collection provenance, fine-tune, register and score a frozen candidate on OpenShift AI."""
import hashlib
import json
from pathlib import Path
import ssl
import sys
import tempfile
import urllib.parse
import urllib.request
import zipfile

import boto3
import torch

from adapt_model import fit_all, calibrate_all
from pipeline_task import BUCKET, PREFIX, ENDPOINT, REGISTRY, encoded, fetch, upload
from score_adaptation import score

ROOT = Path(__file__).resolve().parent
BASE = PREFIX + "/v2"
BLOCKS = {
    "adaptation": ("early_train", "adapt_train", "adapt_validation", "adapt_calibration"),
    "evaluation": ("later_test", "early_regression"),
}


def registry_api(path, body=None):
    sa = Path("/var/run/secrets/kubernetes.io/serviceaccount")
    req = urllib.request.Request(
        REGISTRY + path,
        data=encoded(body) if body is not None else None,
        headers={
            "Authorization": "Bearer " + (sa / "token").read_text().strip(),
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(
        req, context=ssl.create_default_context(cafile=str(sa / "service-ca.crt")), timeout=30
    ) as resp:
        return json.load(resp)


def register(release, parent):
    def ensure(collection, detail, body):
        found = registry_api(
            collection + "?" + urllib.parse.urlencode({"name": body["name"], "pageSize": 100})
        )
        matches = [x for x in found["items"] if x["name"] == body["name"]]
        if len(matches) > 1 or found.get("nextPageToken"):
            raise ValueError("Ambiguous model registry result")
        item = matches[0] if matches else registry_api(collection, body)
        record = registry_api(detail + "/" + item["id"])
        if any(record.get(k) != v for k, v in body.items()):
            raise ValueError("Model Registry readback differs from release")
        return record

    mid = parent["model_id"]
    model = registry_api("/registered_models/" + mid)
    prior = registry_api("/model_versions/" + parent["version_id"])
    artifact = registry_api("/model_artifacts/" + parent["artifact_id"])
    if (
        model["name"] != "warehouse-mission-cost"
        or prior["registeredModelId"] != mid
        or artifact["customProperties"]["sha256"]["string_value"] != release["parent_sha256"]
        or prior["name"] != "v1-" + release["parent_sha256"][:12]
    ):
        raise ValueError("Registered parent differs from the training checkpoint")
    ref = release["files"]["v2.pt"]

    def props(data):
        return {k: {"metadataType": "MetadataStringValue", "string_value": v} for k, v in data.items()}

    keys = ("parent_sha256", "dataset_sha256", "code_sha256", "pipeline_run", "image", "split_sha256")
    version = ensure(
        "/registered_models/" + mid + "/versions",
        "/model_versions",
        dict(
            name="v2-" + ref["sha256"][:12],
            registeredModelId=mid,
            customProperties=props({k: release[k] for k in keys}),
        ),
    )
    child = ensure(
        "/model_versions/" + version["id"] + "/artifacts",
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
    return dict(model=model, version=version, artifact=child, parent=parent, endpoint=REGISTRY)


def execute(series, stage, dataset, run, code, image, work):
    store = boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1")
    cfg = json.loads((ROOT / "protocol.json").read_text())
    policy = json.loads((ROOT / "policy.json").read_text())

    def pull(ref, name):
        return fetch(store, ref, work / name)

    def json_ref(ref, name):
        return json.loads(pull(ref, name).read_text())

    def put(name, value):
        store.put_object(
            Bucket=BUCKET,
            Key=f"{BASE}/runs/{run}/{name}.json",
            Body=encoded(value),
            ContentType="application/json",
        )

    def get(name):
        return json.loads(
            store.get_object(Bucket=BUCKET, Key=f"{BASE}/runs/{run}/{name}.json")["Body"].read()
        )

    m = json_ref(dict(key=f"{BASE}/manifests/{dataset}/manifest.json", sha256=dataset), "manifest.json")
    if (
        m["series"] != series
        or set(m["blocks"]) != set(BLOCKS[series])
        or m["parent"]["sha256"] != cfg["parent_sha256"]
        or m["split"]["sha256"] != cfg["split_sha256"]
    ):
        raise ValueError("Manifest differs from the frozen adaptation protocol")

    def bundle(block):
        return pull(m["blocks"][block]["bundle"], block + ".zip")

    if stage == "validate":
        split = json_ref(m["split"], "split.json")["blocks"]
        seen = set()
        for block, details in m["blocks"].items():
            with zipfile.ZipFile(bundle(block)) as z:
                rows = z.read("examples.jsonl")
                if (
                    hashlib.sha256(rows).hexdigest() != details["index_sha256"]
                    or hashlib.sha256(z.read("pairs.jsonl")).hexdigest() != details["pairs_sha256"]
                ):
                    raise ValueError("Decision index digest mismatch")
                groups = {g["id"]: g["signature"] for g in split[block]}
                found = set()
                for row in map(json.loads, rows.splitlines()):
                    meta = row["metadata"]
                    if meta["signature"] != groups[meta["group"]] or any(
                        f["file"] not in z.NameToInfo or f["t"] > row["inputs"]["cutoff_s"]
                        for f in row["inputs"]["frames"]
                    ):
                        raise ValueError("Invalid physical group or camera exposure")
                    found.add(meta["group"])
                if found != set(groups) or found != set(details["groups"]) or found & seen:
                    raise ValueError("Group allocation mismatch")
                seen.update(found)
        put("validation", dict(groups=len(seen), blocks=list(m["blocks"]), dataset_sha256=dataset))
        return
    if get("validation")["dataset_sha256"] != dataset:
        raise ValueError("Dataset validation missing")
    if stage == "fit":
        bundles = {b: bundle(b) for b in (*cfg["fit_blocks"], cfg["selection_block"])}
        fit_all(pull(m["parent"], "parent.pt"), bundles, cfg, work)
        names = ["fit-v2.json", *(a + "-candidate.pt" for a in cfg["arms"])]
        put("candidate", {n: upload(store, "v2/candidates", work / n) for n in names})
    elif stage == "calibrate":
        c = get("candidate")
        paths = {a: pull(c[a + "-candidate.pt"], a + "-candidate.pt") for a in cfg["arms"]}
        calibrate_all(paths, bundle(cfg["calibration_block"]), work)
        files = {
            n: upload(store, "v2/releases", work / n)
            for n in ["bounds-v2.json", *(a + ".pt" for a in cfg["arms"])]
        }
        files["fit-v2.json"] = c["fit-v2.json"]
        put(
            "release",
            dict(
                files=files,
                parent_sha256=cfg["parent_sha256"],
                code_sha256=code,
                dataset_sha256=dataset,
                pipeline_run=run,
                image=image,
                split_sha256=cfg["split_sha256"],
            ),
        )
    elif stage == "register":
        put("registry-readback", register(get("release"), m["parent_registry"]))
    elif stage == "score":
        release = json_ref(m["release"], "release.json")
        reg = json_ref(m["registration"], "registry.json")
        if (
            reg["artifact"]["customProperties"]["sha256"]["string_value"]
            != release["files"]["v2.pt"]["sha256"]
            or release["parent_sha256"] != cfg["parent_sha256"]
            or release["code_sha256"] != code
        ):
            raise ValueError("Evaluation checkpoints differ from the registered release")
        paths = {a: pull(release["files"][a + ".pt"], a + ".pt") for a in cfg["arms"]}
        paths["v1"] = pull(m["parent"], "parent.pt")
        gates = json_ref(m["split"], "split.json")["release_gates"]
        score({b: bundle(b) for b in BLOCKS[series]}, paths, policy, gates, cfg["seed"], work)
        put(
            "evaluation",
            dict(
                release=m["release"],
                dataset_sha256=dataset,
                files={
                    n: upload(store, "v2/evaluation", work / n)
                    for n in ("scorecard.json", "paired-predictions.jsonl")
                },
            ),
        )
    else:
        raise ValueError(stage)


if __name__ == "__main__":
    torch.set_num_threads(3)
    with tempfile.TemporaryDirectory() as d:
        execute(*sys.argv[1:], Path(d))

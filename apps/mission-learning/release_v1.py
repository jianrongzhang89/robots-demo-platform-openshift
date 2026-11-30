"""Stage audited block bundles, launch the OpenShift AI pipeline, or retrieve its verified release."""
import argparse
import base64
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import urllib.request

import boto3
from kfp import Client
import yaml
from v1_pipeline import CODE_FILES, IMAGE, ROOT, code_digest, compile_pipeline

NS = "warehouse-energy"
BUCKET = "warehouse-missions"
PREFIX = "mission-learning"
SPLIT = ROOT.parents[1] / "docs/validation/warehouse-energy/mission-learning/pilot/split-manifest.json"


def oc(*args):
    return subprocess.check_output(["oc", *args], text=True).strip()


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")


def store_at(endpoint):
    credential = json.loads(oc("get", "secret", "mission-artifact-store", "-n", NS, "-o", "json"))["data"]
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name="us-east-1",
        aws_access_key_id=base64.b64decode(credential["accesskey"]).decode(),
        aws_secret_access_key=base64.b64decode(credential["secretkey"]).decode(),
    )


def upload(store, path, key, expected):
    if sha(path) != expected:
        raise ValueError("Local digest mismatch: " + path.name)
    try:
        existing = store.head_object(Bucket=BUCKET, Key=key)
    except store.exceptions.ClientError as exc:
        if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
            raise
        existing = None
    if existing is None:
        store.upload_file(str(path), BUCKET, key, ExtraArgs={"Metadata": {"sha256": expected}})
    head = store.head_object(Bucket=BUCKET, Key=key)
    if head["Metadata"].get("sha256") != expected or head["ContentLength"] != path.stat().st_size:
        raise ValueError("Staged object readback failed: " + key)


def staging(store, dataset, weights, raw):
    if BUCKET not in {b["Name"] for b in store.list_buckets()["Buckets"]}:
        store.create_bucket(Bucket=BUCKET)
    data = json.loads((dataset / "dataset.json").read_text())
    digest = sha(dataset / "dataset.json")
    for block, b in data["blocks"].items():
        h = b["bundle_sha256"]
        upload(store, dataset / block / "inputs.zip", f"{PREFIX}/inputs/{h}/inputs.zip", h)
    split = data["split_sha256"]
    upload(store, SPLIT, f"{PREFIX}/splits/{split}/split.json", split)
    h = "f37072fd47e89c5e827621c5baffa7500819f7896bbacec160b1a16c560e07ec"
    upload(store, weights, f"{PREFIX}/weights/{h}/resnet18.pth", h)
    archive_refs = {}
    for path in sorted(raw.glob("*.tar.gz")):
        h = sha(path)
        key = f"{PREFIX}/raw/{h}/{path.name}"
        upload(store, path, key, h)
        archive_refs[path.name] = dict(sha256=h, uri=f"s3://{BUCKET}/{key}", bytes=path.stat().st_size)
    if "acquisition-source.tar.gz" not in archive_refs or not all(
        f"shard-{i}.tar.gz" in archive_refs for i in data["acquisition_plans"]
    ):
        raise ValueError("Missing raw acquisition archive")
    upload(
        store,
        dataset / "attempts.jsonl",
        f"{PREFIX}/datasets/{digest}/attempts.jsonl",
        data["receipts_sha256"],
    )
    upload(store, dataset / "dataset.json", f"{PREFIX}/datasets/{digest}/dataset.json", digest)
    return digest, archive_refs


def client():
    host = "https://" + oc("get", "route", "ds-pipeline-mission", "-n", NS, "-o", "jsonpath={.spec.host}")
    return Client(host=host, existing_token=oc("whoami", "-t"), namespace=NS), host


def provision_code():
    name = "mission-v1-code-" + code_digest()[:16]
    spec = dict(
        apiVersion="v1",
        kind="ConfigMap",
        metadata=dict(name=name, namespace=NS),
        immutable=True,
        data={n: (ROOT / n).read_text() for n in CODE_FILES},
    )
    subprocess.run(["oc", "apply", "-f", "-"], input=json.dumps(spec), text=True, check=True)
    actual = json.loads(oc("get", "cm", name, "-n", NS, "-o", "json"))
    if actual["data"] != spec["data"] or not actual["immutable"]:
        raise ValueError("Code mount readback mismatch")


def submit(args):
    if (args.output / "run.json").exists():
        raise ValueError("A run already exists at this output path. Use retrieve.")
    store = store_at(args.endpoint)
    digest, refs = staging(store, args.dataset, args.weights, args.raw)
    raw_index = args.output / "raw-archives.json"
    write(raw_index, refs)
    upload(store, raw_index, f"{PREFIX}/datasets/{digest}/raw-archives.json", sha(raw_index))
    shutil.copyfile(args.dataset / "dataset.json", args.output / "dataset.json")
    provision_code()
    pipeline_file = args.output / "pipeline.yaml"
    compile_pipeline(pipeline_file)
    kfp, host = client()
    name = "Warehouse mission baseline"
    pipeline_id = kfp.get_pipeline_id(name)
    if not pipeline_id:
        pipeline_id = kfp.upload_pipeline(str(pipeline_file), pipeline_name=name, namespace=NS).pipeline_id
    version_name = "frozen-encoder-" + sha(pipeline_file)[:16]
    versions = kfp.list_pipeline_versions(pipeline_id, page_size=100).pipeline_versions or []
    version = next((v for v in versions if v.display_name == version_name), None)
    if version is None:
        version = kfp.upload_pipeline_version(str(pipeline_file), version_name, pipeline_id=pipeline_id)
    experiment = kfp.create_experiment("Warehouse mission learning", namespace=NS)
    run = kfp.run_pipeline(
        experiment.experiment_id,
        "v1 early shifts " + digest[:12],
        pipeline_id=pipeline_id,
        version_id=version.pipeline_version_id,
        params={"dataset": digest},
        enable_caching=False,
        service_account="pipeline-runner-mission",
    )
    record = dict(
        run_id=run.run_id,
        pipeline_id=pipeline_id,
        pipeline_version_id=version.pipeline_version_id,
        experiment_id=experiment.experiment_id,
        endpoint=host,
        dataset_sha256=digest,
        code_sha256=code_digest(),
        image=IMAGE,
    )
    write(args.output / "run.json", record)
    print(json.dumps(record), flush=True)


def retrieve(args):
    record = json.loads((args.output / "run.json").read_text())
    run = client()[0].get_run(record["run_id"])
    state = str(run.state)
    if state != "SUCCEEDED":
        raise RuntimeError("OpenShift AI run state: " + state)
    store = store_at(args.endpoint)
    base = f'{PREFIX}/runs/{record["run_id"]}'
    for key in ("validation", "release", "registration"):
        obj = json.loads(store.get_object(Bucket=BUCKET, Key=f"{base}/{key}.json")["Body"].read())
        write(args.output / (key + ".json"), obj)
    release = json.loads((args.output / "release.json").read_text())
    if (
        any(release[k] != record[k] for k in ("code_sha256", "dataset_sha256", "image"))
        or release["pipeline_run"] != record["run_id"]
    ):
        raise ValueError("Pipeline release identity mismatch")
    registration = json.loads((args.output / "registration.json").read_text())
    registry_host = oc(
        "get",
        "route",
        "warehouse-mission-registry-https",
        "-n",
        "rhoai-model-registries",
        "-o",
        "jsonpath={.spec.host}",
    )
    registry = f"https://{registry_host}/api/model_registry/v1alpha3"
    headers = {"Authorization": "Bearer " + oc("whoami", "-t")}
    entries = {}
    for kind, collection in (
        ("model", "registered_models"),
        ("version", "model_versions"),
        ("artifact", "model_artifacts"),
    ):
        url = f"{registry}/{collection}/{registration[kind + '_id']}"
        request = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            entries[kind] = json.load(response)
    artifact = entries["artifact"]
    model_ref = release["files"]["v1.pt"]
    if (
        artifact["uri"] != model_ref["uri"]
        or artifact["customProperties"]["sha256"]["string_value"] != model_ref["sha256"]
        or entries["version"]["registeredModelId"] != entries["model"]["id"]
        or entries["version"]["customProperties"]["pipeline_run"]["string_value"] != record["run_id"]
    ):
        raise ValueError("Registry artifact does not match the pipeline checkpoint")
    write(args.output / "registry-readback.json", {"endpoint": registry, **entries})
    for name, ref in release["files"].items():
        if name.endswith(".pt") and name != "v1.pt":
            continue
        directory = args.checkpoints if name.endswith(".pt") else args.output
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        store.download_file(BUCKET, ref["key"], str(path))
        if sha(path) != ref["sha256"]:
            raise ValueError("Release artifact digest mismatch: " + name)
    record["state"] = state
    record["created_at"] = run.created_at.isoformat()
    record["finished_at"] = run.finished_at.isoformat()
    compiled = next(yaml.safe_load_all((args.output / "pipeline.yaml").read_text()))
    tasks = compiled["root"]["dag"]["tasks"]
    record["stages"] = {
        tasks[t.display_name]["taskInfo"]["name"]: {
            "state": str(t.state),
            "started_at": t.start_time.isoformat() if t.start_time else None,
            "finished_at": t.end_time.isoformat() if t.end_time else None,
        }
        for t in run.run_details.task_details
        if t.display_name in tasks
    }
    if len(record["stages"]) != len(tasks) or any(
        s["state"] != "SUCCEEDED" for s in record["stages"].values()
    ):
        raise ValueError("Pipeline stage readback is incomplete")
    write(args.output / "run.json", record)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    send = sub.add_parser("submit")
    for name in ("dataset", "weights", "raw"):
        send.add_argument("--" + name, type=Path, required=True)
    get = sub.add_parser("retrieve")
    get.add_argument("--checkpoints", type=Path, required=True)
    for cmd in (send, get):
        cmd.add_argument(
            "--endpoint", required=True, help="S3 endpoint through an authorized project port-forward"
        )
        cmd.add_argument("--output", type=Path, required=True)
    args = p.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    (submit if args.command == "submit" else retrieve)(args)

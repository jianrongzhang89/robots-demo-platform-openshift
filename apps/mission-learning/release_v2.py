"""Stage audited data, submit versioned OpenShift AI pipelines, and verify their outputs."""
import argparse
import json
import subprocess
from pathlib import Path

import yaml
from release_v1 import NS, BUCKET, SPLIT, client, oc, sha, store_at, upload, write
from v2_pipeline import FILES, IMAGE, ROOT, code_digest, compile_pipeline

EVIDENCE = SPLIT.parent.parent
PREFIX = "mission-learning"
BASE = PREFIX + "/v2"


def read(path):
    return json.loads(path.read_text())


def stage(store, file, prefix, name=None):
    digest = sha(file)
    key = f"{prefix}/{digest}/{name or file.name}"
    upload(store, file, key, digest)
    return dict(key=key, sha256=digest, uri=f"s3://{BUCKET}/{key}")


def manifest(args, store):
    dataset = read(args.dataset / "dataset.json")
    prior = EVIDENCE / "v1"
    blocks = {}
    for name, block in dataset["blocks"].items():
        bundle = stage(store, args.dataset / name / "inputs.zip", PREFIX + "/inputs")
        if bundle["sha256"] != block["bundle_sha256"]:
            raise ValueError("Unaudited inputs")
        blocks[name] = dict(block, bundle=bundle)
    if args.series == "adaptation":
        early = read(prior / "dataset.json")["blocks"]["early_train"]
        digest = early["bundle_sha256"]
        blocks["early_train"] = dict(
            early, bundle=dict(key=f"{PREFIX}/inputs/{digest}/inputs.zip", sha256=digest)
        )
    ref = stage(store, args.dataset / "dataset.json", BASE + "/datasets")
    attempts = stage(store, args.dataset / "attempts.jsonl", BASE + "/receipts")
    if attempts["sha256"] != dataset["receipts_sha256"]:
        raise ValueError("Attempt ledger mismatch")
    m = dict(
        series=args.series,
        split=stage(store, SPLIT, PREFIX + "/splits", "split.json"),
        blocks=blocks,
        parent=read(prior / "release.json")["files"]["v1.pt"],
        parent_registry=read(prior / "registration.json"),
        dataset=ref,
        attempts=attempts,
    )
    if args.series == "evaluation":
        parent = args.output.parent
        m.update(
            release=stage(store, parent / "release.json", BASE + "/freezes"),
            registration=stage(store, parent / "registry-readback.json", BASE + "/freezes"),
        )
    file = args.output / "manifest.json"
    write(file, m)
    return stage(store, file, BASE + "/manifests")["sha256"]


def provision():
    code = {name: p.read_text() for name, p in FILES.items()}
    name = "mission-v2-code-" + code_digest()[:16]
    cm = dict(
        apiVersion="v1", kind="ConfigMap", metadata=dict(namespace=NS, name=name), immutable=True, data=code
    )
    subprocess.run(["oc", "apply", "-f", "-"], input=json.dumps(cm), text=True, check=True)
    actual = json.loads(oc("get", "cm", name, "-n", NS, "-o", "json"))
    if actual["data"] != code or not actual["immutable"]:
        raise ValueError("Training source readback mismatch")


def submit(args, store):
    if (args.output / "run.json").exists():
        raise ValueError("Run already submitted")
    digest = manifest(args, store)
    provision()
    path = args.output / "pipeline.yaml"
    compile_pipeline(args.series, path)
    kfp, host = client()
    name = "Warehouse mission " + args.series
    pid = kfp.get_pipeline_id(name)
    if not pid:
        pid = kfp.upload_pipeline(str(path), pipeline_name=name, namespace=NS).pipeline_id
    version_name = "revision-" + sha(path)[:16]
    versions = kfp.list_pipeline_versions(pid, page_size=100).pipeline_versions or []
    version = next((v for v in versions if v.display_name == version_name), None)
    if version is None:
        version = kfp.upload_pipeline_version(str(path), version_name, pipeline_id=pid)
    exp = kfp.create_experiment("Warehouse mission learning", namespace=NS)
    run = kfp.run_pipeline(
        exp.experiment_id,
        "v2 " + args.series + " " + digest[:12],
        pipeline_id=pid,
        version_id=version.pipeline_version_id,
        params={"dataset": digest},
        enable_caching=False,
        service_account="pipeline-runner-mission",
    )
    record = dict(
        run_id=run.run_id,
        experiment_id=exp.experiment_id,
        pipeline_id=pid,
        pipeline_version_id=version.pipeline_version_id,
        endpoint=host,
        dataset_sha256=digest,
        code_sha256=code_digest(),
        image=IMAGE,
    )
    write(args.output / "run.json", record)
    print(run.run_id, flush=True)


def retrieve(args, store):
    record = read(args.output / "run.json")
    run = client()[0].get_run(record["run_id"])
    if str(run.state) != "SUCCEEDED":
        raise RuntimeError("Run state " + str(run.state))
    keys = (
        ["validation", "release", "registry-readback"]
        if args.series == "adaptation"
        else ["validation", "evaluation"]
    )
    objects = {}
    for k in keys:
        key = f"{BASE}/runs/{run.run_id}/{k}.json"
        obj = json.loads(store.get_object(Bucket=BUCKET, Key=key)["Body"].read())
        write(args.output / (k + ".json"), obj)
        objects[k] = obj
    release = objects.get("release", objects.get("evaluation"))
    if release["dataset_sha256"] != record["dataset_sha256"]:
        raise ValueError("Incorrect dataset in release")
    if args.series == "adaptation":
        if release["pipeline_run"] != run.run_id or release["code_sha256"] != record["code_sha256"]:
            raise ValueError("Run provenance mismatch")
        reg = objects["registry-readback"]
        if release["files"]["v2.pt"]["uri"] != reg["artifact"]["uri"]:
            raise ValueError("Unregistered checkpoint")
    for name, ref in release["files"].items():
        directory = EVIDENCE / "runtime/v2/release" if name.endswith(".pt") else args.output
        directory.mkdir(parents=True, exist_ok=True)
        file = directory / name
        store.download_file(BUCKET, ref["key"], str(file))
        if sha(file) != ref["sha256"]:
            raise ValueError("Invalid artifact " + name)
    tasks = next(yaml.safe_load_all((args.output / "pipeline.yaml").read_text()))["root"]["dag"]["tasks"]
    record["stages"] = {
        tasks[t.display_name]["taskInfo"]["name"]: str(t.state)
        for t in run.run_details.task_details
        if t.display_name in tasks
    }
    if len(record["stages"]) != len(tasks) or set(record["stages"].values()) != {"SUCCEEDED"}:
        raise ValueError("Incomplete pipeline stages")
    record.update(
        state=str(run.state), created_at=run.created_at.isoformat(), finished_at=run.finished_at.isoformat()
    )
    write(args.output / "run.json", record)


def raw(args, store):
    paths = [args.raw.parent / "acquisition-source.tar.gz", *sorted(args.raw.glob("shard-*.tar.gz"))]
    expected = {f"shard-{i}.tar.gz" for i in read(args.dataset / "dataset.json")["acquisition_plans"]}
    if {p.name for p in paths[1:]} != expected:
        raise ValueError("Missing raw shards")
    paths.append(args.raw.parent / "libWarehouseTelemetry.so")
    refs = {p.name: dict(stage(store, p, BASE + "/raw"), bytes=p.stat().st_size) for p in paths}
    file = args.output / "raw-archives.json"
    write(file, refs)
    stage(store, file, BASE + "/raw-indices")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("command", choices=["submit", "retrieve", "raw"])
    p.add_argument("series", choices=["adaptation", "evaluation"])
    p.add_argument("--endpoint", required=True)
    p.add_argument("--dataset", type=Path)
    p.add_argument("--raw", type=Path)
    p.add_argument("--output", type=Path, required=True)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    {"submit": submit, "retrieve": retrieve, "raw": raw}[a.command](a, store_at(a.endpoint))

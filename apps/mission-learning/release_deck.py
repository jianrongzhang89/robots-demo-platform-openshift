"""Submit or retrieve the transfer-deck runs, register v3 and verify each released artifact."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import urllib.request
import urllib.parse

from deck_pipeline import FILES, IMAGE, code_digest, compile_pipeline
from release_v1 import NS, BUCKET, client, oc, store_at, sha, write
from release_v2 import EVIDENCE, stage, read

BASE = "mission-learning/transfer-deck"


def register(release):
    parent = read(EVIDENCE / "v1/registration.json")
    host = oc(
        "get",
        "route",
        "warehouse-mission-registry-https",
        "-n",
        "rhoai-model-registries",
        "-o",
        "jsonpath={.spec.host}",
    )
    url = f"https://{host}/api/model_registry/v1alpha3"
    headers = {"Authorization": "Bearer " + oc("whoami", "-t"), "Content-Type": "application/json"}

    def api(path, body=None):
        req = urllib.request.Request(
            url + path, data=json.dumps(body).encode() if body is not None else None, headers=headers
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.load(resp)

    def ensure(collection, detail, body):
        listing = api(collection + "?" + urllib.parse.urlencode(dict(name=body["name"], pageSize=100)))
        matches = [x for x in listing["items"] if x["name"] == body["name"]]
        if len(matches) > 1 or listing.get("nextPageToken"):
            raise ValueError("Ambiguous registry entry")
        ref = matches[0] if matches else api(collection, body)
        saved = api(detail + "/" + ref["id"])
        if any(saved[k] != v for k, v in body.items()):
            raise ValueError("Registry readback differs")
        return saved

    model = api("/registered_models/" + parent["model_id"])
    prior = api("/model_versions/" + parent["version_id"])
    art = api("/model_artifacts/" + parent["artifact_id"])
    if (
        model["name"] != "warehouse-mission-cost"
        or prior["registeredModelId"] != model["id"]
        or art["customProperties"]["sha256"]["string_value"] != release["parent_sha256"]
    ):
        raise ValueError("Registered parent differs")
    ref = release["files"]["v3.pt"]

    def props(values):
        return {k: dict(metadataType="MetadataStringValue", string_value=v) for k, v in values.items()}

    version = ensure(
        "/registered_models/" + model["id"] + "/versions",
        "/model_versions",
        dict(
            name="v3-" + ref["sha256"][:12],
            registeredModelId=model["id"],
            customProperties=props(
                {
                    k: release[k]
                    for k in (
                        "parent_sha256",
                        "dataset_sha256",
                        "pipeline_run",
                        "code_sha256",
                        "image",
                        "split_sha256",
                    )
                }
            ),
        ),
    )
    artifact = ensure(
        "/model_versions/" + version["id"] + "/artifacts",
        "/model_artifacts",
        dict(
            name="checkpoint-" + ref["sha256"][:12],
            artifactType="model-artifact",
            uri=ref["uri"],
            modelFormatName="PyTorch",
            modelFormatVersion="1",
            customProperties=props(dict(sha256=ref["sha256"])),
        ),
    )
    return dict(model=model, version=version, artifact=artifact, parent=parent, endpoint=url)


def submit(a, store):
    if (a.output / "run.json").exists():
        raise ValueError("Run already submitted")
    ds = read(a.dataset / "dataset.json")
    refs = {b: stage(store, a.dataset / (b + ".zip"), BASE + "/inputs") for b in ds["blocks"]}
    if any(refs[b]["sha256"] != r["sha256"] for b, r in ds["blocks"].items()):
        raise ValueError("Dataset bundle changed")
    m = dict(
        phase=a.phase,
        blocks=refs,
        parent=read(EVIDENCE / "v1/release.json")["files"]["v1.pt"],
        protocol_sha256=ds["protocol_sha256"],
        ledger=stage(store, a.dataset / "receipts.json", BASE + "/receipts"),
        dataset=stage(store, a.dataset / "dataset.json", BASE + "/datasets"),
    )
    old = read(EVIDENCE / "v1/dataset.json")["blocks"]["early_train"]
    if ds["legacy_reference_pairs_sha256"] != old["pairs_sha256"]:
        raise ValueError("Legacy clear reference changed")
    if a.phase == "adapt":
        digest = old["bundle_sha256"]
        m["early"] = dict(sha256=digest, key=f"mission-learning/inputs/{digest}/inputs.zip")
    else:
        prior = read(a.output.parent / "release.json")
        reg = read(a.output.parent / "registry-readback.json")
        if reg["artifact"]["uri"] != prior["files"]["v3.pt"]["uri"] or prior["code_sha256"] != code_digest():
            raise ValueError("Candidate differs from registered freeze")
        m["candidates"] = {k: prior["files"][k + ".pt"] for k in ("v3", "vision", "telemetry")}
    write(a.output / "manifest.json", m)
    digest = stage(store, a.output / "manifest.json", BASE + "/manifests")["sha256"]
    shutil.copyfile(a.dataset / "dataset.json", a.output / "dataset.json")
    name = "mission-deck-code-" + code_digest()[:16]
    cm = dict(
        apiVersion="v1",
        kind="ConfigMap",
        metadata=dict(name=name, namespace=NS),
        immutable=True,
        data={n: p.read_text() for n, p in FILES.items()},
    )
    subprocess.run(["oc", "apply", "-f", "-"], input=json.dumps(cm), text=True, check=True)
    path = a.output / "pipeline.yaml"
    compile_pipeline(a.phase, path)
    kfp, host = client()
    title = "Warehouse transfer deck " + a.phase
    pid = (
        kfp.get_pipeline_id(title)
        or kfp.upload_pipeline(str(path), pipeline_name=title, namespace=NS).pipeline_id
    )
    vname = "revision-" + sha(path)[:16]
    versions = kfp.list_pipeline_versions(pid, page_size=100).pipeline_versions or []
    version = next((v for v in versions if v.display_name == vname), None)
    if version is None:
        version = kfp.upload_pipeline_version(str(path), vname, pipeline_id=pid)
    exp = kfp.create_experiment("Warehouse mission learning", namespace=NS)
    r = kfp.run_pipeline(
        exp.experiment_id,
        title + " " + digest[:12],
        pipeline_id=pid,
        version_id=version.pipeline_version_id,
        params=dict(dataset=digest),
        enable_caching=False,
        service_account="pipeline-runner-mission",
    )
    write(
        a.output / "run.json",
        dict(
            run_id=r.run_id,
            endpoint=host,
            pipeline_id=pid,
            pipeline_version_id=version.pipeline_version_id,
            code_sha256=code_digest(),
            dataset_sha256=digest,
            image=IMAGE,
        ),
    )


def retrieve(a, store):
    record = read(a.output / "run.json")
    r = client()[0].get_run(record["run_id"])
    if str(r.state) != "SUCCEEDED":
        raise RuntimeError("Run state " + str(r.state))
    result = json.loads(
        store.get_object(Bucket=BUCKET, Key=f"{BASE}/runs/{r.run_id}/result.json")["Body"].read()
    )
    if result["pipeline_run"] != r.run_id or any(
        record[k] != result[k] for k in ("dataset_sha256", "code_sha256", "image")
    ):
        raise ValueError("Pipeline identity mismatch")
    for n, ref in result["files"].items():
        folder = a.checkpoints if n.endswith(".pt") else a.output
        folder.mkdir(parents=True, exist_ok=True)
        store.download_file(BUCKET, ref["key"], str(folder / n))
        if sha(folder / n) != ref["sha256"]:
            raise ValueError("Artifact readback mismatch")
    if a.phase == "adapt":
        write(a.output / "registry-readback.json", register(result))
    write(a.output / ("release.json" if a.phase == "adapt" else "evaluation.json"), result)
    write(
        a.output / "run.json",
        dict(
            record,
            state=str(r.state),
            created_at=r.created_at.isoformat(),
            finished_at=r.finished_at.isoformat(),
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("submit", "retrieve"))
    p.add_argument("phase", choices=("adapt", "test"))
    p.add_argument("--dataset", type=Path)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--checkpoints", type=Path, default=EVIDENCE / "runtime/v3/checkpoints")
    p.add_argument("--endpoint", required=True)
    a = p.parse_args()
    a.output.mkdir(parents=True, exist_ok=True)
    (submit if a.action == "submit" else retrieve)(a, store_at(a.endpoint))

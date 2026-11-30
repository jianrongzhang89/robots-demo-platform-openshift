"""Render a private, versioned KServe endpoint from its registered artifact and verified release."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
V1 = ROOT.parents[1] / "docs/validation/warehouse-energy/mission-learning/v1"
NAME = "warehouse-mission-v1"
NAMESPACE = "warehouse-energy"


def render(version="v1", release_dir=None):
    if version not in ("v1", "v2", "v3"):
        raise ValueError("Unknown model version")
    name = "warehouse-mission-" + version
    directory = release_dir or V1.parent / version
    run, release, registry = [
        json.loads((directory / f).read_text())
        for f in ("run.json", "release.json", "registry-readback.json")
    ]
    ref = release["files"][version + ".pt"]
    image = release["image"]
    if (
        run["state"] != "SUCCEEDED"
        or registry["artifact"]["uri"] != ref["uri"]
        or registry["artifact"]["customProperties"]["sha256"]["string_value"] != ref["sha256"]
    ):
        raise ValueError("Registry and release disagree")
    if version == "v1":
        code_hash = hashlib.sha256(
            b"".join(
                n.encode() + b"\0" + (ROOT / n).read_bytes()
                for n in ("model.py", "train.py", "pipeline_task.py")
            )
        ).hexdigest()
    else:
        if version == "v3":
            from deck_pipeline import code_digest
        else:
            from v2_pipeline import code_digest
        code_hash = code_digest()
    if run["code_sha256"] != code_hash or release["code_sha256"] != code_hash:
        raise ValueError("Training source changed")
    identity = dict(
        model_sha256=ref["sha256"],
        preprocessing_sha256=hashlib.sha256((ROOT / "model.py").read_bytes()).hexdigest(),
        dataset_sha256=run["dataset_sha256"],
        uri=ref["uri"],
        version=registry["version"]["name"],
    )
    code = {n: (ROOT / n).read_text() for n in ("model.py", "serve.py")}
    entry = "serve.py"
    if version in ("v2", "v3"):
        entry = "serve_version.py" if version == "v3" else "serve_candidate.py"
        code[entry] = (ROOT / entry).read_text()
    code["identity.json"] = json.dumps(identity, sort_keys=True)
    cm = name + "-" + hashlib.sha256(json.dumps(code, sort_keys=True).encode()).hexdigest()[:12]

    def obj(api, kind, name, **kwargs):
        return dict(apiVersion=api, kind=kind, metadata=dict(name=name, namespace=NAMESPACE), **kwargs)

    mounts = [
        dict(name="code", mountPath="/opt/mission", readOnly=True),
        dict(name="weights", mountPath="/mnt/mission"),
    ]
    resources = dict(requests=dict(cpu="100m", memory="512Mi"), limits=dict(cpu="3", memory="2Gi"))
    init = dict(
        name="restore-checkpoint",
        image=image,
        command=["python", "/opt/mission/" + entry, "restore"],
        resources=resources,
        volumeMounts=mounts,
        env=[
            dict(name=name, valueFrom=dict(secretKeyRef=dict(name="mission-artifact-store", key=key)))
            for name, key in (("AWS_ACCESS_KEY_ID", "accesskey"), ("AWS_SECRET_ACCESS_KEY", "secretkey"))
        ],
    )
    container = dict(
        name="kserve-container",
        image=image,
        command=["python", "/opt/mission/" + entry, "serve"],
        ports=[dict(containerPort=8080, name="http1")],
        volumeMounts=[mounts[0], dict(mounts[1], readOnly=True)],
        readinessProbe=dict(httpGet=dict(path="/ready", port=8080), periodSeconds=2),
        resources=resources,
    )
    runtime = obj(
        "serving.kserve.io/v1alpha1",
        "ServingRuntime",
        name,
        spec=dict(
            supportedModelFormats=[dict(name="warehouse-mission", version="1", autoSelect=False)],
            protocolVersions=["v1"],
            multiModel=False,
            storageHelper=dict(disabled=True),
            containers=[container],
        ),
    )
    isvc = obj(
        "serving.kserve.io/v1beta1",
        "InferenceService",
        name,
        spec=dict(
            predictor=dict(
                minReplicas=1,
                maxReplicas=1,
                initContainers=[init],
                volumes=[dict(name="code", configMap=dict(name=cm)), dict(name="weights", emptyDir={})],
                model=dict(
                    modelFormat=dict(name="warehouse-mission", version="1"),
                    runtime=name,
                    protocolVersion="v1",
                    resources=resources,
                ),
            )
        ),
    )
    isvc["metadata"]["annotations"] = {
        "serving.kserve.io/deploymentMode": "Standard",
        "serving.kserve.io/visibility": "cluster-local",
        "security.opendatahub.io/enable-auth": "true",
    }
    isvc["metadata"]["labels"] = {
        "opendatahub.io/dashboard": "true",
        "modelregistry.opendatahub.io/registered-model-id": registry["model"]["id"],
        "modelregistry.opendatahub.io/model-version-id": registry["version"]["id"],
        "modelregistry.opendatahub.io/name": "warehouse-mission-registry",
    }
    selector = {"serving.kserve.io/inferenceservice": name, "component": "predictor"}
    policy = obj(
        "networking.k8s.io/v1",
        "NetworkPolicy",
        name,
        spec=dict(
            podSelector=dict(matchLabels=selector),
            policyTypes=["Ingress"],
            ingress=[
                {
                    "from": [{"podSelector": {"matchLabels": {"mission-client": NAME}}}],
                    "ports": [{"port": 8443, "protocol": "TCP"}],
                }
            ],
        ),
    )
    client = name + "-client"
    role = obj(
        "rbac.authorization.k8s.io/v1",
        "Role",
        client,
        rules=[
            dict(
                apiGroups=["serving.kserve.io"],
                resources=["inferenceservices"],
                resourceNames=[name],
                verbs=["get"],
            )
        ],
    )
    bind = obj(
        "rbac.authorization.k8s.io/v1",
        "RoleBinding",
        client,
        roleRef=dict(apiGroup="rbac.authorization.k8s.io", kind="Role", name=client),
        subjects=[dict(kind="ServiceAccount", name=NAME + "-client", namespace=NAMESPACE)],
    )
    return dict(
        apiVersion="v1",
        kind="List",
        items=[
            obj("v1", "ConfigMap", cm, immutable=True, data=code),
            runtime,
            isvc,
            *([obj("v1", "ServiceAccount", client)] if version == "v1" else []),
            role,
            bind,
            policy,
        ],
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", choices=["v1", "v2", "v3"], default="v1")
    parser.add_argument("--release-dir", type=Path)
    options = parser.parse_args()
    print(json.dumps(render(options.version, options.release_dir)))

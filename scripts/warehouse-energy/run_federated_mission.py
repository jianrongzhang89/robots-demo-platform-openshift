#!/usr/bin/env python3
"""Launch one isolated OpenShift warehouse delivery, save its recording, then remove its pods."""
import argparse
import base64
import io
import json
from pathlib import Path
import shlex
import subprocess
import tarfile
import uuid

import yaml

from mission_federation import ROLES, STATE, topics
from mission_scene import ROOT, SOURCE

NS = "warehouse-energy"
ROUTER = "docker.io/eclipse/zenoh@sha256:137310456cc7a75d955063513207c737f25071fbb74fd7641835c50ab8e3369f"
BRIDGE = "docker.io/eclipse/zenoh-bridge-ros2dds@sha256:38f162ae5236412f4f02e77927e22585356f7e706db39ec1c6194b9bd0d05b18"
DOMAINS = {"gazebo": 84, "rmf": 85, "nav2": 86}
SCRIPTS = Path("scripts/warehouse-energy")
CONFIG = Path("config/warehouse-energy")
MOUNT = dict(name="config", mountPath="/mission", readOnly=True)


def bridge(role, router):
    pubs, subs = ([STATE], []) if role == "gazebo" else ([], [STATE])
    for target in ROLES if role == "gazebo" else [role]:
        command, result, status = topics(target)
        outgoing, incoming = (pubs, subs) if role == "gazebo" else (subs, pubs)
        outgoing.append(command)
        incoming.extend([result, status])
    allow = dict(publishers=[f"^{p}$" for p in pubs], subscribers=[f"^{s}$" for s in subs])
    return dict(
        mode="client",
        plugins=dict(ros2dds=dict(domain=DOMAINS[role], allow=allow)),
        connect=dict(endpoints=[f"tcp/{router}:7447"], exit_on_failure=False, timeout_ms=-1),
        scouting=dict(multicast=dict(enabled=False)),
    )


def sources():
    files = [
        "mission_scene",
        "mission_trial",
        "mission_pilot",
        "mission_sizing",
        "mission_audit",
        "mission_client",
        "mission_navigation",
        "mission_federation",
        "run_mission_motion",
        "run_mission_learning",
        "build_fixture",
        "build_navigation",
        "build_mission_examples",
        "transfer_deck",
    ]
    paths = [SCRIPTS / (f + ".py") for f in files]
    paths.extend([SCRIPTS / "MissionCart.cc", SCRIPTS / "WarehouseTelemetry.cc", SOURCE.relative_to(ROOT)])
    paths.extend(
        CONFIG / name
        for name in ("mission-learning-v1.json", "mission-serving-v1.json", "mission-transfer-deck-v3.json")
    )
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as buf:
        for path in paths:
            buf.add(ROOT / path, arcname=str(path))
    return base64.b64encode(stream.getvalue()).decode()


def runtime_command(args):
    if args.scenario:
        cmd = ["run_mission_motion.py", args.scenario, "/work/run"]
    else:
        cmd = [
            "transfer_deck.py",
            "drive",
            args.version,
            str(args.payload),
            "/mission/identities.json",
            "--output",
            "/work/run",
        ]
        if args.checkpoint_service:
            cmd.append("--checkpoint-service")
    cmd[0] = str(SCRIPTS / cmd[0])
    return (
        """set -eo pipefail
cd /work
trap 'tail -n 30 /work/run/*.log || true' ERR
tar -xzf /mission/source.tar.gz
source /opt/ros/jazzy/setup.bash
source /opt/rmf_demos_ws/install/setup.bash
if [[ $MISSION_ROLE == gazebo ]]; then
    for plugin in WarehouseTelemetry MissionCart; do
        g++ -std=c++17 -shared -fPIC scripts/warehouse-energy/$plugin.cc -o lib$plugin.so $(pkg-config --cflags --libs gz-sim8 gz-plugin2-register)
    done
fi
python3 -u """
        + shlex.join(cmd + ["--rtf", str(args.rtf)])
        + """
touch /work/complete
echo MISSION_COMPLETE
exec sleep infinity
"""
    )


def topology(args, run):
    router = run + "-router"

    def resource(kind, role, **body):
        labels = {"mission-run": run, "mission-role": role}
        if role == "gazebo":
            labels["mission-client"] = "warehouse-mission-v1"
        return dict(
            apiVersion="v1",
            kind=kind,
            metadata=dict(name=run + "-" + role, namespace=NS, labels=labels),
            **body,
        )

    data = {
        "cyclonedds.xml": (ROOT / "config/cyclonedds/hotel-nav2-rmf.xml").read_text(),
        "router.json5": (ROOT / "helm/multi-robot-demo/files/zenoh-router.json5").read_text(),
        **{r + ".json5": json.dumps(bridge(r, router)) for r in DOMAINS},
    }
    if args.identities:
        data["identities.json"] = json.dumps(json.loads(args.identities.read_text()))
    config = resource("ConfigMap", "config", data=data, binaryData={"source.tar.gz": sources()})
    volume = dict(name="config", configMap=dict(name=run + "-config"))
    service = resource(
        "Service",
        "router",
        spec=dict(
            selector={"mission-run": run, "mission-role": "router"}, ports=[dict(port=7447, name="zenoh")]
        ),
    )
    policy = resource(
        "NetworkPolicy",
        "router",
        spec=dict(
            podSelector=dict(matchLabels=service["spec"]["selector"]),
            policyTypes=["Ingress"],
            ingress=[
                {
                    "from": [{"podSelector": {"matchLabels": {"mission-run": run}}}],
                    "ports": [{"protocol": "TCP", "port": 7447}],
                }
            ],
        ),
    )
    policy["apiVersion"] = "networking.k8s.io/v1"
    resources = dict(requests=dict(cpu="100m", memory="128Mi"), limits=dict(cpu="500m", memory="512Mi"))
    hub = dict(
        name="router",
        image=ROUTER,
        command=["/zenohd", "-c", "/mission/router.json5"],
        readinessProbe=dict(tcpSocket=dict(port=7447), periodSeconds=2),
        volumeMounts=[MOUNT],
        resources=resources,
    )

    def pod(role, **spec):
        for container in spec["containers"]:
            container["securityContext"] = dict(
                allowPrivilegeEscalation=False, capabilities=dict(drop=["ALL"])
            )
        return resource(
            "Pod",
            role,
            spec=dict(
                restartPolicy="Never",
                activeDeadlineSeconds=900,
                securityContext=dict(runAsNonRoot=True, seccompProfile=dict(type="RuntimeDefault")),
                terminationGracePeriodSeconds=5,
                automountServiceAccountToken=role == "gazebo",
                **spec,
            ),
        )

    objects = [config, policy, service, pod("router", volumes=[volume], containers=[hub])]
    # Reuse the qualified image, pull account and emptyDir budget. The pull grant is provisioned separately.
    worker = list(yaml.safe_load_all((ROOT / CONFIG / "mission-motion-worker.yaml").read_text()))[-1]["spec"]
    baseline = worker["containers"][0]
    for role, domain in DOMAINS.items():
        dds = dict(
            ROS_DOMAIN_ID=str(domain),
            ROS_DISTRO="jazzy",
            RMW_IMPLEMENTATION="rmw_cyclonedds_cpp",
            CYCLONEDDS_URI="file:///mission/cyclonedds.xml",
        )

        def env(**extra):
            return [dict(name=k, value=v) for k, v in (dds | extra).items()]

        runtime = dict(
            baseline,
            command=["/bin/bash", "-c", runtime_command(args)],
            env=env(MISSION_ROLE=role, ROS_LOG_DIR="/work/ros-log", GZ_IP="127.0.0.1", GZ_PARTITION=run),
            volumeMounts=baseline["volumeMounts"] + [MOUNT],
        )
        sidecar = dict(
            name="bridge",
            image=BRIDGE,
            command=["/zenoh-bridge-ros2dds", "-c", f"/mission/{role}.json5"],
            env=env(),
            volumeMounts=[MOUNT],
            resources=resources,
        )
        objects.append(
            pod(
                role,
                serviceAccountName=worker["serviceAccountName"],
                volumes=[volume] + worker["volumes"],
                containers=[runtime, sidecar],
            )
        )
    return objects


def oc(*args, **kwargs):
    return subprocess.run(["oc", "-n", NS, *args], check=True, **kwargs)


def launch(args):
    run = "mission-" + uuid.uuid4().hex[:10]
    objects = topology(args, run)
    if args.render:
        print(yaml.safe_dump_all(objects))
        return
    args.output.mkdir(parents=True, exist_ok=False)
    logs = args.output / "pods"
    logs.mkdir()
    print(run, flush=True)
    sim = run + "-gazebo"
    selector = "mission-run=" + run
    try:
        for obj in objects:
            oc("create", "-f", "-", input=json.dumps(obj).encode())
            if obj["kind"] == "Pod" and obj["metadata"]["name"] == run + "-router":
                oc("wait", "--for=condition=Ready", "pod/" + run + "-router", "--timeout=180s")
        oc("wait", "--for=condition=Ready", "pods", "-l", selector, "--timeout=180s")
        oc(
            "exec",
            sim,
            "-c",
            "runtime",
            "--",
            "bash",
            "-c",
            "until test -f /work/complete; do sleep 1; done",
            timeout=680,
        )
        oc("cp", "--retries=2", "-c", "runtime", sim + ":/work/run/.", str(args.output), timeout=120)
        for role, names in {"rmf": ("schedule", "dispatcher"), "nav2": ("planner", "lifecycle")}.items():
            for name in names:
                with (logs / (name + ".log")).open("wb") as log:
                    oc(
                        "exec",
                        run + "-" + role,
                        "-c",
                        "runtime",
                        "--",
                        "cat",
                        f"/work/run/{name}.log",
                        stdout=log,
                        timeout=15,
                    )
        print((args.output / "federation.json").read_text())
        print((args.output / "outcome.json").read_text())
    finally:
        try:
            for obj in objects:
                if obj["kind"] != "Pod":
                    continue
                name = obj["metadata"]["name"]
                for container in obj["spec"]["containers"]:
                    c = container["name"]
                    with (logs / f"{name}-{c}.log").open("wb") as log:
                        subprocess.run(
                            ["oc", "-n", NS, "logs", name, "-c", c, "--request-timeout=10s"], stdout=log
                        )
        finally:
            oc("delete", "pods,service,configmap,networkpolicy", "-l", selector, "--wait=false")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    mode = p.add_mutually_exclusive_group(required=True)
    from run_mission_motion import SCENARIOS

    mode.add_argument("--scenario", choices=SCENARIOS, help="run_mission_motion scenario, e.g. quiet-left")
    mode.add_argument("--version", choices=["v1", "v3"], help="Transfer deck model")
    p.add_argument("--identities", type=Path)
    p.add_argument("--payload", type=float, choices=[0, 0.5], default=0.0)
    p.add_argument("--checkpoint-service", action="store_true")
    p.add_argument("--rtf", type=float, default=4.0)
    p.add_argument("--output", type=Path)
    p.add_argument("--render", action="store_true")
    args = p.parse_args()
    if args.scenario and (args.checkpoint_service or args.identities or args.payload):
        p.error("Checkpoint and payload options require --version")
    if args.version and not args.identities:
        p.error("--version requires --identities")
    if not args.render and not args.output:
        p.error("--output is required for a live delivery")
    launch(args)

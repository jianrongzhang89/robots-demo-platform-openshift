"""Compile the four-stage v1 pipeline and its content-addressed code mount."""
import argparse
import hashlib
from pathlib import Path

from kfp import compiler, dsl, kubernetes

IMAGE = "registry.redhat.io/rhoai/odh-pipeline-runtime-pytorch-cuda-py312-rhel9@sha256:f35ce6caacf4e34d8301f1867c67227cbafdcf76abd6588b09df7960a55ea869"
CODE_FILES = ("model.py", "train.py", "pipeline_task.py")
ROOT = Path(__file__).resolve().parent


def code_digest():
    h = hashlib.sha256()
    for name in CODE_FILES:
        h.update(name.encode() + b"\0" + (ROOT / name).read_bytes())
    return h.hexdigest()


def compile_pipeline(output):
    code = code_digest()
    cm = "mission-v1-code-" + code[:16]

    @dsl.container_component
    def mission_stage(stage: str, dataset: str, run: str):
        return dsl.ContainerSpec(
            image=IMAGE,
            command=["python", "/opt/mission/pipeline_task.py"],
            args=["--stage", stage, "--dataset", dataset, "--run", run, "--code", code, "--image", IMAGE],
        )

    @dsl.pipeline(
        name="warehouse-mission-v1",
        description="Fit, calibrate and register the fixed-encoder warehouse baseline.",
    )
    def pipeline(dataset: str):
        previous = None
        for stage in ("validate", "fit", "calibrate", "register"):
            task = mission_stage(stage=stage, dataset=dataset, run=dsl.PIPELINE_JOB_ID_PLACEHOLDER)
            task.set_display_name(stage.capitalize()).set_caching_options(False)
            task.set_cpu_request("50m").set_cpu_limit("3").set_memory_request("512Mi").set_memory_limit("3Gi")
            kubernetes.use_config_map_as_volume(task, cm, "/opt/mission")
            kubernetes.use_secret_as_env(
                task,
                "mission-artifact-store",
                {"accesskey": "AWS_ACCESS_KEY_ID", "secretkey": "AWS_SECRET_ACCESS_KEY"},
            )
            if previous is not None:
                task.after(previous)
            previous = task

    compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(output))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("output", type=Path)
    compile_pipeline(p.parse_args().output)

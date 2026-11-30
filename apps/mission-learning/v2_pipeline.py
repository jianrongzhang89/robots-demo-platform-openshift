"""Compile the immutable adaptation and subsequent held-out scoring pipelines."""
import hashlib
from kfp import compiler, dsl, kubernetes
from v1_pipeline import ROOT, IMAGE, CODE_FILES

REPO = ROOT.parents[1]
FILES = {n: ROOT / n for n in (*CODE_FILES, "adapt_model.py", "score_adaptation.py", "v2_tasks.py")}
FILES.update(
    {
        "mission_client.py": REPO / "scripts/warehouse-energy/mission_client.py",
        "protocol.json": REPO / "config/warehouse-energy/mission-adaptation-v2.json",
        "policy.json": REPO / "config/warehouse-energy/mission-serving-v1.json",
    }
)
STAGES = {"adaptation": ("validate", "fit", "calibrate", "register"), "evaluation": ("validate", "score")}


def code_digest():
    return hashlib.sha256(
        b"".join(n.encode() + b"\0" + p.read_bytes() for n, p in sorted(FILES.items()))
    ).hexdigest()


def compile_pipeline(series, path):
    code = code_digest()

    @dsl.container_component
    def stage_task(stage: str, dataset: str, run: str):
        return dsl.ContainerSpec(
            image=IMAGE,
            command=["python", "/opt/mission/v2_tasks.py"],
            args=[series, stage, dataset, run, code, IMAGE],
        )

    @dsl.pipeline(name="warehouse-mission-" + series)
    def pipeline(dataset: str):
        previous = None
        for stage in STAGES[series]:
            task = stage_task(stage=stage, dataset=dataset, run=dsl.PIPELINE_JOB_ID_PLACEHOLDER)
            task.set_display_name(stage.capitalize()).set_caching_options(False)
            task.set_cpu_request("250m").set_cpu_limit("4").set_memory_request("768Mi").set_memory_limit(
                "6Gi"
            )
            kubernetes.use_config_map_as_volume(task, "mission-v2-code-" + code[:16], "/opt/mission")
            kubernetes.use_secret_as_env(
                task,
                "mission-artifact-store",
                {"accesskey": "AWS_ACCESS_KEY_ID", "secretkey": "AWS_SECRET_ACCESS_KEY"},
            )
            if previous is not None:
                task.after(previous)
            previous = task

    compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(path))

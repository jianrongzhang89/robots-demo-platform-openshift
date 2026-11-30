"""Compile the content-addressed transfer-deck pipeline and its training or evaluation stage."""
import hashlib
from kfp import compiler, dsl, kubernetes
from v1_pipeline import ROOT, IMAGE, CODE_FILES

FILES = {n: ROOT / n for n in (*CODE_FILES, "deck_model.py", "deck_task.py")}
FILES["protocol.json"] = ROOT.parents[1] / "config/warehouse-energy/mission-transfer-deck-v3.json"


def code_digest():
    return hashlib.sha256(
        b"".join(n.encode() + b"\0" + p.read_bytes() for n, p in sorted(FILES.items()))
    ).hexdigest()


def compile_pipeline(phase, path):
    code = code_digest()

    @dsl.container_component
    def run_stage(dataset: str, run: str):
        return dsl.ContainerSpec(
            image=IMAGE,
            command=["python", "/opt/mission/deck_task.py"],
            args=[phase, dataset, run, code, IMAGE],
        )

    @dsl.pipeline(name="warehouse-transfer-deck-" + phase)
    def pipeline(dataset: str):
        task = run_stage(dataset=dataset, run=dsl.PIPELINE_JOB_ID_PLACEHOLDER).set_caching_options(False)
        task.set_display_name(
            "Fine-tune bay head and calibrate bounds"
            if phase == "adapt"
            else "Compare frozen policies on matched trips"
        )
        task.set_cpu_request("250m").set_cpu_limit("4").set_memory_request("768Mi").set_memory_limit("4Gi")
        kubernetes.use_config_map_as_volume(task, "mission-deck-code-" + code[:16], "/opt/mission")
        kubernetes.use_secret_as_env(
            task,
            "mission-artifact-store",
            {"accesskey": "AWS_ACCESS_KEY_ID", "secretkey": "AWS_SECRET_ACCESS_KEY"},
        )

    compiler.Compiler().compile(pipeline_func=pipeline, package_path=str(path))

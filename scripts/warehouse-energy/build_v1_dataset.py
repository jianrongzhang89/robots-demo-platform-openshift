"""Reaudit early missions and package only causally available frames for each v1 block."""
import argparse
from collections import Counter
from pathlib import Path
import tempfile
import zipfile

from build_mission_examples import assemble, jsonl, load_attempts
from mission_audit import read, require, sha
from mission_early import EARLY, SPLIT, assigned
from mission_scene import write_json


def build(raw, output, blocks=EARLY):
    require(not output.exists(), "Choose a fresh dataset directory")
    manifest = read(SPLIT)
    count = read(raw / "shard-0/plan.json")["workers"]
    plans = [assigned(manifest, i, count, blocks) for i in range(count)]
    missions, attempts = load_attempts(raw, plans, sha(SPLIT))
    stages = {}
    for block in blocks:
        rows = [m for m in missions if m["job"]["block"] == block]
        examples, pairs = assemble(rows)
        if block not in EARLY:
            from adaptation_labels import enrich

            enrich(raw, block, rows, examples, pairs)
        groups = {g["id"] for g in manifest["blocks"][block]}
        require({r["metadata"]["group"] for r in examples} == groups, "Missing decision groups")
        directory = output / block
        directory.mkdir(parents=True)
        jsonl(directory / "examples.jsonl", examples)
        jsonl(directory / "pairs.jsonl", pairs)
        paths = sorted({f["file"] for r in examples for f in r["inputs"]["frames"]})
        with zipfile.ZipFile(directory / "inputs.zip", "x") as archive:
            files = [(name, raw / name) for name in paths]
            files.extend((name, directory / name) for name in ("examples.jsonl", "pairs.jsonl"))
            for name, path in files:
                # Discard filesystem mtimes so rebuilding the same evidence reproduces the bundle digest.
                archive.writestr(zipfile.ZipInfo(name), path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
        stages[block] = dict(
            traversals=len(rows),
            examples=dict(Counter(r["metadata"]["task"] for r in examples)),
            groups=sorted(groups),
            frames=len(paths),
            bundle_sha256=sha(directory / "inputs.zip"),
            index_sha256=sha(directory / "examples.jsonl"),
            pairs_sha256=sha(directory / "pairs.jsonl"),
        )
    jsonl(output / "attempts.jsonl", attempts)
    write_json(
        output / "dataset.json",
        dict(
            split_sha256=sha(SPLIT),
            builder_sha256={
                name: sha(Path(__file__).with_name(name))
                for name in (
                    "build_v1_dataset.py",
                    "build_mission_examples.py",
                    "mission_audit.py",
                    "mission_early.py",
                    "mission_sizing.py",
                    *(("adaptation_labels.py", "collect_adaptation.py") if blocks != EARLY else ()),
                )
            },
            blocks=stages,
            attempts=len(attempts),
            accepted=len(missions),
            receipts_sha256=sha(output / "attempts.jsonl"),
            acquisition_plans={str(i): sha(raw / f"shard-{i}" / "plan.json") for i in range(count)},
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("raw", type=Path)
    p.add_argument("--output", required=True, type=Path)
    p.add_argument("--series", choices=["early", "adaptation", "evaluation"], default="early")
    args = p.parse_args()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    if args.output.exists():
        p.error("Choose a fresh output directory")
    with tempfile.TemporaryDirectory(dir=args.output.parent) as tmp:
        stage = Path(tmp) / "dataset"
        build(
            args.raw,
            stage,
            {
                "early": EARLY,
                "adaptation": ("adapt_train", "adapt_validation", "adapt_calibration"),
                "evaluation": ("later_test", "early_regression"),
            }[args.series],
        )
        stage.rename(args.output)

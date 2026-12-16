"""Reaudit both Gazebo traversals and join their measured durations to the same pre-entry observation."""
import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path
from statistics import median
import tempfile
import zipfile

from mission_audit import artifact_hashes, audit_trial, check_bay_resets, read, require, sha, table
from mission_scene import FIXTURE, Mission, write_json
from transfer_deck import PROTOCOL, PHASES, jobs


def build(raw, early, output, phase, protocol=PROTOCOL):
    config = read(protocol)
    early_pairs = [json.loads(s) for s in (early / "pairs.jsonl").read_text().splitlines()]
    references = defaultdict(list)
    for p in early_pairs:
        if p["task"] == "bay" and p["regime"] == "clear":
            for side, t in p["bay_s"].items():
                references[p["payload_kg"], side].append(t)
    pairs = defaultdict(dict)
    receipts = []
    count = read(raw / "shard-0/plan.json")["workers"]
    plan_hashes = {}
    for i in range(count):
        shard = raw / f"shard-{i}"
        plan = read(shard / "plan.json")
        expected = list(jobs(config, phase, i, count))
        require(
            plan["jobs"] == expected
            and plan["protocol_sha256"] == sha(protocol)
            and plan["fixture_sha256"] == sha(FIXTURE),
            "Different frozen allocation",
        )
        plan_hashes[str(i)] = sha(shard / "plan.json")
        rs = [read(f) for f in sorted(shard.glob("*.receipt.json"))]
        receipts.extend(dict(shard=i, **r) for r in rs)
        accepted = {r["mission"]: r for r in rs if r["status"] == "accepted"}
        require(
            len(accepted) == sum(r["status"] == "accepted" for r in rs)
            and set(accepted) == {j["case"]["name"] for j in expected},
            "Missing or duplicate action",
        )
        for job in expected:
            case = Mission(**job["case"])
            rec = accepted[case.name]
            run = shard / rec["directory"]
            require(
                sha(run / "artifacts-sha256.json") == rec["raw_sha256"]
                and read(run / "artifacts-sha256.json") == artifact_hashes(run),
                "Raw digest mismatch",
            )
            cfg = read(FIXTURE) | job["overrides"]
            require(cfg == read(run / "effective-fixture.json"), "Different physical fixture")
            result = audit_trial(run, cfg, case, job["seed"])
            energy = table(run / "energy.csv")
            require(
                float(min(energy["soc_fraction"])) >= 0.20 and result["delivery_s"] <= 900,
                "Reserve or deadline violation",
            )
            pairs[job["block"], job["pair"]][case.side] = (
                job,
                run,
                result,
                rec,
                float(min(energy["soc_fraction"])),
            )
    blocks = {}
    for block in PHASES[phase]:
        rows = []
        outcomes = []
        files = {}
        for (b, key), arms in sorted(pairs.items()):
            if b != block:
                continue
            check_bay_resets([v[2] for v in arms.values()])
            job, anchor, _, _, _ = arms["left"]
            obs = read(anchor / "examples.json")["inputs"]["bay_entry"]
            for f in obs["frames"]:
                path = anchor / f["file"]
                f["file"] = path.relative_to(raw).as_posix()
                files[f["file"]] = path
            actual = {}
            for side, (j, run, result, receipt, soc) in arms.items():
                require(job["overrides"] == j["overrides"], "Unmatched physical alternatives")
                cfg = read(run / "effective-fixture.json")
                baseline = median(references[cfg["payload_kg"], side])
                meta = dict(
                    task="bay",
                    block=block,
                    group=j["group"],
                    pair=key,
                    side=side,
                    payload_kg=cfg["payload_kg"],
                    measured=run.relative_to(raw).as_posix(),
                    raw_sha256=receipt["raw_sha256"],
                    anchor=anchor.relative_to(raw).as_posix(),
                )
                rows.append(
                    dict(
                        metadata=meta,
                        inputs=dict(
                            obs, candidate_waypoints_xy_m=[cfg["nodes"][side + k] for k in ("_in", "_out")]
                        ),
                        target=dict(extra_bay_s=result["bay_s"] - baseline),
                    )
                )
                actual[side] = dict(
                    bay_s=result["bay_s"],
                    modeled_wh=result["modeled_wh"],
                    middle_speed_mps=result["bay_middle_speed_mps"],
                    clearance_m=result["pallet_clearance_m"],
                    minimum_soc=soc,
                )
            outcomes.append(
                dict(
                    pair=key,
                    group=job["group"],
                    load=cfg["payload_kg"],
                    deck_side=cfg.get("transfer_deck", {}).get("side"),
                    marker_side=job["slow_side"],
                    actions=actual,
                )
            )
        file = output / (block + ".zip")
        with zipfile.ZipFile(file, "x") as z:

            def put(n, blob):
                z.writestr(zipfile.ZipInfo(n), blob, compress_type=zipfile.ZIP_DEFLATED)

            for n, p in sorted(files.items()):
                put(n, p.read_bytes())
            for n, rs in (("examples", rows), ("pairs", outcomes)):
                put(n + ".jsonl", "".join(json.dumps(r, allow_nan=False) + "\n" for r in rs))
        blocks[block] = dict(
            sha256=sha(file), pairs=len(outcomes), groups=sorted({r["group"] for r in outcomes})
        )
    write_json(output / "receipts.json", receipts)
    write_json(
        output / "dataset.json",
        dict(
            phase=phase,
            blocks=blocks,
            protocol_sha256=sha(protocol),
            legacy_reference_pairs_sha256=sha(early / "pairs.jsonl"),
            receipts_sha256=sha(output / "receipts.json"),
            plans=plan_hashes,
            status=Counter(r["status"] for r in receipts),
            first_attempt_unix=min(r["started_unix"] for r in receipts),
        ),
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=PHASES)
    p.add_argument("--protocol", type=Path, default=PROTOCOL)
    for n in ("raw", "early_train", "output"):
        p.add_argument(n, type=Path)
    a = p.parse_args()
    require(not a.output.exists(), "Use a fresh dataset path")
    with tempfile.TemporaryDirectory(dir=a.output.parent) as d:
        stage = Path(d) / "data"
        stage.mkdir()
        build(a.raw, a.early_train, stage, a.phase, a.protocol)
        stage.rename(a.output)

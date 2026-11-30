"""Connect online decisions to counterfactual labels and physical outcomes during the independent export."""
from mission_audit import read, require, table
from mission_scene import ROOT


def enrich(raw, block, missions, examples, pairs):
    lookup = {m["source"]: m for m in missions}
    online = {}
    identity = read(ROOT / "config/warehouse-energy/mission-serving-v1.json")["identity"]
    for pair in pairs:
        task = pair["task"]
        key = "route" if task == "aisle" else "side"
        outcomes = {}
        decisions = {}
        for source in pair["sources"]:
            m = lookup[source]
            actual = m["result"]
            action = actual[key]
            battery = table(raw / source / "energy.csv")
            outcomes[action] = dict(
                duration_s=actual["delivery_s"],
                modeled_wh=actual["modeled_wh"],
                minimum_soc=float(min(battery["soc_fraction"])),
                clearance_m=actual["pallet_clearance_m"],
            )
            if block == "adapt_train":
                logged = read(raw / source / "model-decision.json")
                require(
                    logged["identity"] == identity
                    and logged["executed"] == action
                    and logged["pair"] == pair["pair"]
                    and logged["group"] == pair["group"]
                    and logged["cutoff_s"] == m["inputs"]["cutoff_s"]
                    and logged["mode"] == "served"
                    and logged["applied_age_sim_s"] <= 1.5,
                    "Online decision and measured action disagree",
                )
                decisions[logged["role"]] = dict(source=source, **logged)
        pair["outcomes"] = outcomes
        if decisions:
            first = decisions["v1_policy"]
            other = decisions["matched_alternative"]
            require(
                first["chosen"] == first["executed"] != other["executed"],
                "Pair did not execute the model and alternative",
            )
            online[pair["pair"]] = first
            pair["online_decisions"] = decisions
    if online:
        for row in examples:
            meta = row["metadata"]
            first = online[meta["pair"]]
            if meta["task"] == "aisle":
                # The direct arm supplies the wait label even when v1 originally drove the bypass.
                m = lookup[first["source"]]
                meta.update(acquisition=m["source"], raw_sha256=m["raw_sha256"])
                row["inputs"] = m["inputs"]
            meta["collection_role"] = (
                "v1_policy" if meta["acquisition"] == first["source"] else "matched_alternative"
            )
            meta["behavior_model_sha256"] = identity["model_sha256"]

"""Bounded client for the registered mission model and the flat warehouse's local dispatch rule."""
import base64
import gzip
import http.client
import json
import math
from pathlib import Path
import ssl
import time
import urllib.error
import urllib.request
import uuid

ENDPOINT = (
    "https://warehouse-mission-v1-predictor.warehouse-energy.svc:8443/v1/models/warehouse-mission-v1:predict"
)
ACCOUNT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
DEADLINE_S = 1.0


def encode_request(task, obs, candidates, read):
    streams = ("fixed",) if task == "aisle" else ("rgb", "depth")
    selected = []
    for stream in streams:
        frames = [f for f in obs["frames"] if f["stream"] == stream]
        if len(frames) < 2 or any(b["t"] <= a["t"] for a, b in zip(frames, frames[1:])):
            raise ValueError("missing_frame")
        selected.extend([frames[0], frames[-1]])
    cutoff = obs["cutoff_s"]
    if any(not cutoff - 1.5 <= f["t"] <= cutoff for f in selected) or any(
        cutoff - f["t"] > 0.65 for f in selected[1::2]
    ):
        raise ValueError("stale_frame")
    if task == "bay" and [f["t"] for f in selected[:2]] != [f["t"] for f in selected[2:]]:
        raise ValueError("unpaired_depth")
    state = obs["telemetry"]
    if any(not 0 <= cutoff - state[k] <= 0.2 for k in ("pose_s", "energy_sample_s")):
        raise ValueError("stale_telemetry")
    views = dict(obs, frames=selected)
    payload = dict(
        task=task,
        observation=views,
        candidates=candidates,
        request_id=uuid.uuid4().hex,
        pixels={f["file"]: base64.b64encode(read(f["file"])).decode() for f in selected},
    )
    return payload["request_id"], gzip.compress(
        json.dumps(payload, allow_nan=False).encode(), compresslevel=1
    )


class Client:
    def __init__(
        self, identity, endpoint=ENDPOINT, cafile=ACCOUNT / "service-ca.crt", token_file=ACCOUNT / "token"
    ):
        self.identity, self.endpoint, self.token = identity, endpoint, token_file
        self.context = ssl.create_default_context(cafile=str(cafile))

    def predict(self, task, obs, candidates, read, deadline=DEADLINE_S):
        started = time.monotonic()
        row = dict(
            task=task, cutoff_s=obs["cutoff_s"], expected_identity=self.identity, deadline_ms=deadline * 1000
        )
        try:
            rid, body = encode_request(task, obs, candidates, read)
            row["request_id"] = rid
            req = urllib.request.Request(
                self.endpoint,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "Content-Encoding": "gzip",
                    "Authorization": "Bearer " + self.token.read_text().strip(),
                },
            )
            remaining = deadline - (time.monotonic() - started)
            if remaining <= 0:
                raise TimeoutError()
            with urllib.request.urlopen(req, context=self.context, timeout=remaining) as response:
                result = json.loads(response.read(32768))
            if time.monotonic() - started > deadline:
                raise TimeoutError()
            if (
                result.get("identity") != self.identity
                or result.get("request_id") != rid
                or result.get("cutoff_s") != obs["cutoff_s"]
            ):
                raise ValueError("wrong_response_identity")
            costs = result["predictions"]
            if set(costs) != set(candidates) or any(
                not (0 <= v["seconds"] <= v["upper_s"] < math.inf) for v in costs.values()
            ):
                raise ValueError("invalid_prediction")
            row.update(mode="served", predictions=costs, identity=result["identity"])
        except (
            TimeoutError,
            urllib.error.URLError,
            http.client.HTTPException,
            OSError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            reason = (
                "deadline"
                if isinstance(exc, TimeoutError) or isinstance(getattr(exc, "reason", None), TimeoutError)
                else str(exc)
            )
            row.update(mode="fallback", reason=reason)
        return dict(row, latency_ms=(time.monotonic() - started) * 1000)


def select_aisle(policy, state, result):
    if not math.isfinite(state["soc_fraction"]) or not 0 <= state["soc_fraction"] <= 1:
        raise ValueError("Invalid battery state")
    ref = policy["payloads"][str(state["payload_kg"])]
    occupancy = "".join("1" if c["occupied"] else "0" for c in state["crossings"])
    forecast = result.get("predictions", {}).get("direct") or ref["queue_wait"].get(
        occupancy, ref["unknown_wait"]
    )
    costs = {}
    for route in ("direct", "bypass"):
        wait = forecast["seconds"] if route == "direct" else 0.0
        upper = forecast["upper_s"] if route == "direct" else 0.0
        wh = ref["direct_clear_wh" if route == "direct" else "bypass_wh"]
        upper_seconds = ref["clear_duration_s"][route] + upper + policy["bay_budget_s"]
        reserve = (
            state["soc_fraction"]
            - (wh + ref["idle_w"] * (upper + policy["bay_budget_s"]) / 3600 + ref["return_wh"])
            / policy["capacity_wh"]
        )
        costs[route] = dict(
            mean_wh=wh + ref["idle_w"] * wait / 3600,
            upper_duration_s=upper_seconds,
            return_soc=reserve,
            feasible=reserve >= policy["reserve_fraction"] and upper_seconds <= policy["deadline_s"],
        )
    feasible = [r for r in costs if costs[r]["feasible"]]
    choice = min(feasible, key=lambda r: costs[r]["mean_wh"]) if feasible else None
    return dict(selected=choice, candidates=costs, wait=forecast)

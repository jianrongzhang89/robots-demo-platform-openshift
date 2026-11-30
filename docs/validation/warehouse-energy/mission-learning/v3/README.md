# Fine-tuning for a new loading bay

**Fine-tuning cut mean bay crossing time from 76.4 to 58.8 seconds on 24 new Gazebo layouts.** On each layout, the robot drove empty and loaded. V1 chose the faster path in 21 of the 48 decisions. V3 chose it in all 48. The paired mean saving was **17.6 seconds per crossing** (95% interval 15.7–19.8), above the 5-second target set before training. Both versions also chose the faster path on all 24 decisions in the original-style bays. [Paired scorecard](evaluation/scorecard.json) · [Per-decision forecasts and measurements](evaluation/decisions.jsonl)

**Show the change on one delivery.** Open the replay with **Empty** selected and press **Play**. The blue deck is on the left. V1 drove the shared lane in 68.5 seconds. V3 took the deck in 48.2 seconds. Select **0.5 kg** to see v3 predict an extra 52.1 seconds on that same deck and 24.0 seconds in the shared lane. Both robots then took the shared lane and finished the crossing in about 69 seconds. Each trace comes from a separate completed RMF/Nav2 delivery using the served model. The energy column covers the whole simulated delivery. [Open the interactive replay](replay.html) · [Four recorded deliveries](deliveries.json) · [Live recordings](live-archives.json)

| Model at the new bay | Faster choices out of 48 | Mean crossing time |
| --- | ---: | ---: |
| V1, camera and telemetry before fine-tuning | 21 | 76.4 s |
| V3, fine-tuned with camera and telemetry | 48 | 58.8 s |
| Fine-tuned with camera input alone | 22 | 72.9 s |
| Fine-tuned with telemetry alone | 24 | 72.8 s |
| Programmed site rule using camera and payload | 48 | 58.8 s |

The camera shows which side contains the deck. Payload telemetry tells the robot whether it is carrying a load. Fine-tuning on measured crossing times let v3 use those facts together. The largest gain came on loaded trips, where the mean crossing fell from 98.7 to 69.5 seconds. A programmer given the depot rule in advance achieved the same decisions. The measured improvement applies to local navigation in this simulated depot. [Breakdown by payload and qualification checks](qualification.json)

The held-out comparison scores each model's choice against two independently driven paths for each payload and layout. The interval resamples whole layouts, keeping empty and loaded trips together. Acquisition recorded 144 accepted evaluation traversals on the first attempt, including the original-style bays. A separate CPU replay of all four checkpoints and the programmed rule reproduced all 360 decisions across the two sets. [Evaluation pipeline](evaluation/run.json) · [Independent replay](evaluation/independent-replay.json) · [Held-out recordings](evaluation/raw-archives.json) · [Serving deployment](deployment.json) · [Evidence index](evidence.json)

## What changed in the warehouse

In the original warehouse, an orange marker identified the slow side of a pallet. The registered v1 already chose the faster side on every marked test pair. This experiment adds a transfer deck on one side and a shared packing lane on the other. The blue deck and its ribs are visible before the robot commits to either path. The deck changes sides across layouts. Each layout is traversed empty and with a 0.5 kg load. [Original v1/v2 result](../v2/README.md) · [Scenario and frozen protocol](../../../../../config/warehouse-energy/mission-transfer-deck-v3.json)

The Gazebo controller enforces the site's assumed speed limits. The deck permits 0.087–0.100 m/s empty and 0.026–0.033 m/s loaded. The shared lane permits 0.046–0.054 m/s at either payload. Limits, deck shade, panel position and pallet dimensions vary across layouts. The task models a site operating rule. Field validation would require measuring the corresponding speeds, times and energy on a real robot. [Scene and speed enforcement](../../../../../scripts/warehouse-energy/mission_scene.py)

## What the model learned from earlier trips

The robot started each paired traversal at the same bay approach. For every layout and payload, it drove both the left and right paths. The recorder captured RGB-D, calibration, pose, speed, payload and battery telemetry before the fork. Pose and wheel traces later established the executed side, travel time, envelope clearance and modeled energy. The exporter projects both candidate paths onto the **same** left-trial pre-entry observation. A target is the observed time above the median ordinary clear passage for that payload and side, taken from v1's early training set. The model receives neither the surface assignment nor the speed caps. [Acquisition](../../../../../scripts/warehouse-energy/transfer_deck.py) · [Independent label export](../../../../../scripts/warehouse-energy/build_deck_dataset.py)

| Use | Layouts | Traversals | Use of outcomes |
| --- | ---: | ---: | --- |
| Train | 24 | 96 | Tune the bay head, mixed with 96 earlier bay examples |
| Select checkpoint | 8 | 32 | Choose the epoch with the lowest forecast error |
| Calibrate | 20 | 80 | Estimate an upper error bound grouped by layout |
| Later transfer decks | 24 | 96 | Measure paired decisions after registration |
| Fresh original-style bays | 12 | 48 | Check for regression on the orange-marker task |

OpenShift AI initialized all three updates from the registered v1 checkpoint. V3 updates the existing two-layer bay regressor with camera and telemetry inputs. The image encoder, dispatch head, energy calculation and inference input schema carry over from v1. Two comparison updates mask the camera or the numeric robot telemetry during both fitting and scoring. Camera-only retains the geometry used to project each path onto RGB-D. Telemetry-only retains the candidate waypoints. A deterministic site rule reads the color from the actual image and applies a known payload rule. It provides a benchmark for a depot that already knows the relationship. [Fine-tuning implementation](../../../../../apps/mission-learning/deck_model.py) · [Training history and tensor digests](fit.json) · [OpenShift AI run](run.json) · [Registered version](registry-readback.json)

Training gave the numeric payload channel extra weight during optimization so a single payload value could influence the update alongside 512 image features. The training code folds this scaling into the fitted layer for serving. The development set selected epoch 60 for v3. Mean absolute error was 3.69 seconds for the combined model, 15.16 seconds for camera-only, and 13.49 seconds for telemetry-only at their selected epochs. Grouped calibration produced an upper offset of 13.83 seconds for v3. A robot service account then shadowed each endpoint on all 16 development observations. Maximum checkpoint-to-endpoint discrepancy was under 0.0003 seconds, with p95 latency of 172 ms for v1 and 193 ms for v3. [Shadow measurements](shadow.json)

## Reproduce

Use the simulator image and the robot client service account from the existing worker manifest. Extract the simulator archive into the worker’s `/work`; it contains the matching telemetry plugin. For this run there were 12 isolated workers with two Gazebo processes each. Use a unique `I` from 0 to 11. Each worker verifies accepted attempts on resume. [Worker manifest](../../../../../config/warehouse-energy/mission-motion-worker.yaml) · [Adaptation recordings and simulator source](raw-archives.json)

```sh
cd /work
python3 scripts/warehouse-energy/transfer_deck.py collect adapt \
  --shard "$I" --workers 12 --jobs 2 --rtf 6 --output "/work/adapt/shard-$I"
```

Copy the complete shard directories to `runs/adapt/`. Use the registered v1 early-training pairs as the clear reference, an authenticated `oc` session, and a local port forward to the project MinIO service on 18738. The submission environment uses KFP, kfp-kubernetes and boto3. The CPU replay tools use PyTorch, torchvision, NumPy and Pillow. Wait for the OpenShift AI run to succeed before retrieving it.

```sh
python3 scripts/warehouse-energy/build_deck_dataset.py adapt runs/adapt EARLY_TRAIN_DIR runs/adapt-dataset
python apps/mission-learning/release_deck.py submit adapt --dataset runs/adapt-dataset \
  --output runs/v3 --endpoint http://127.0.0.1:18738
python apps/mission-learning/release_deck.py retrieve adapt --checkpoints runs/checkpoints \
  --output runs/v3 --endpoint http://127.0.0.1:18738
python apps/mission-learning/render_serving.py --version v3 --release-dir runs/v3 | oc apply -f -
```

After the checkpoint is registered, collect and export `test` into separate raw and dataset directories. Submit and retrieve `test` with `--output runs/v3/evaluation`. That command verifies the release and registry record in its parent directory. Use `qualify_deck_serving.py reference` and `check` to compare the endpoints with local checkpoints. On the robot worker, build or copy `libMissionCart.so` into the parent of the live output directories. With ROS Jazzy and the RMF workspace sourced, run the two versions with each payload using the same identities file. Each simultaneous ROS process needs its own ROS domain and Gazebo partition.

```sh
python3 scripts/warehouse-energy/transfer_deck.py drive v3 0.5 identities.json \
  --rtf 4 --output /work/live/p1-v3
python3 scripts/warehouse-energy/build_deck_replay.py runs/live identities.json \
  runs/v3/evaluation/scorecard.json runs/v3
```

The replay builder expects the four directories `p0-v1`, `p0-v3`, `p1-v1` and `p1-v3`. It rechecks RMF task completion, the Nav2 plan, recorded wheel motion, model identity, freshness, clearance and battery reserve. [Acquisition and live driver](../../../../../scripts/warehouse-energy/transfer_deck.py) · [Replay builder](../../../../../scripts/warehouse-energy/build_deck_replay.py)

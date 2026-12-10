# Can a robot learn which path to take from earlier missions?

**Demo rerun · 10 December 2026.** When the robot was empty, the fine-tuned model took the transfer deck and crossed the bay **20.5 seconds faster** than v1. With a 0.5 kg load, the same model switched to the shared lane. The replay compares four Gazebo deliveries: one at each payload for the registered v1 baseline (`v1-6a31e8c79a00`) and its large-data v3 update (`v3-f06b9ff1f114`). [Recorded deliveries and model versions](validation/warehouse-energy/mission-learning/review-20261210/README.md)

## Watch the robot make the decision

[Build the interactive replay from the archived recordings](validation/warehouse-energy/mission-learning/review-20261210/README.md#build-the-offline-replay), then open the resulting `replay.html` in a browser. It works offline. In all four recordings the robot took the direct aisle to the same pallet on layout `bay-3400000`. The blue deck is on the left and the shared lane is on the right. The replay clocks start at bay entry.

1. Select **Empty** and press **Play**. V1 takes the shared lane (**68.9 s**); v3 takes the deck (**48.4 s**).
2. Select **0.5 kg**. The deck hasn’t moved, but v3 now predicts **54.8 s** of extra time on the deck versus **22.3 s** in the shared lane, relative to a clear passage. Both versions take the shared lane: **69.2 s** for v1 and **69.0 s** for v3.

## Demo architecture

The simulator and robot software run together in an OpenShift worker. The robot sends observations to an OpenShift AI model endpoint at two points in each delivery. Open-RMF coordinates the aisle itinerary, Nav2 plans the path around the pallet, and the wheel controller drives it in Gazebo. Training runs separately on data from completed trips.

```mermaid
flowchart TB
    pipeline["OpenShift AI Pipelines"] <-->|datasets and checkpoints| store[("MinIO object storage")]
    pipeline -.->|release records lineage| registry["OpenShift AI Model Registry"]
    store -->|weights| serving["KServe endpoints for v1 and v3"]
    registry -.->|model identity| serving
    serving <-->|HTTPS requests and forecasts| runner["ROS 2 mission runner"]
    runner <-->|sensors and wheel commands| sim["Gazebo robot"]
    runner <-->|tasks and paths| nav["Open-RMF and Nav2"]
    runner -->|recordings for replay builder| browser["Offline HTML replay"]
```

After collection, the operator archives mission recordings and stages the datasets in MinIO. The training pipeline reads its inputs there and writes its fitted weights back. The release tool registers the checkpoint’s location and checksum alongside its parent version and training run. Each KServe service loads the corresponding weights from MinIO. The robot authenticates to the selected service and checks the model identity on each response. [OpenShift resources](../apps/mission-learning/openshift-ai.yaml) · [Release tool](../apps/mission-learning/release_deck.py) · [Serving configuration](../apps/mission-learning/render_serving.py)

At bay entry the model crops two color frames around each candidate path. A shared ResNet-18 encoder extracts the visual features. The bay predictor combines them with depth measurements, path geometry, payload, speed and battery state to estimate extra seconds for each side. The second predictor uses the same encoder for the dispatch decision. V3 fine-tunes only the bay predictor. [PyTorch model and input preparation](../apps/mission-learning/model.py)

## Run a live delivery

Each run uses one model version and one payload. Both versions use the same aisle predictor at dispatch. The fine-tuned predictor comes into play after the aisles rejoin, just before the robot must choose a side of the pallet.

```mermaid
sequenceDiagram
    participant R as Robot runner
    participant AI as KServe v1 or v3
    participant RMF as Open-RMF
    participant N as Nav2
    R->>AI: Fixed camera and crossing telemetry
    AI-->>R: Direct-aisle wait and upper bound
    R->>RMF: Dispatch selected aisle
    RMF-->>R: Waypoints to bay entry
    R->>AI: RGB-D, payload and candidate paths
    AI-->>R: Predicted extra time for left and right
    R->>N: Request path with temporary bay costs
    N-->>R: Path around pallet to arrival
    R->>R: Drive and record motion
    R->>RMF: Report arrival
```

At dispatch, the runner selects the lowest modeled-energy aisle that meets the delivery deadline and battery reserve. At the bay, it adds a bounded cost to free map cells on the slower side. Nav2 plans around obstacles and the controller enforces the depot speed limits. If the prediction is late, stale or from the wrong model, the runner uses its local queue estimate for dispatch or the geometric map for bay planning. The four recorded deliveries all used verified model responses. [Robot client](../scripts/warehouse-energy/mission_client.py) · [Motion controller](../scripts/warehouse-energy/run_mission_motion.py) · [RMF and Nav2 integration](../scripts/warehouse-energy/mission_navigation.py)

**To run it again**, follow the [checkpoint-pinned worker and replay commands](validation/warehouse-energy/mission-learning/review-20261210/README.md#reproduce). The large-data v3 used a separate private KServe endpoint; the shared v3 endpoint still serves the earlier checkpoint. The [replay builder](../scripts/warehouse-energy/build_deck_replay.py) verifies both decisions on each trip, checks the RMF waypoints, and compares the Nav2 path with the driven trajectory.

## Fine-tune the model from earlier missions

In the original warehouse, an orange marker identified the slow side, and v1 already chose correctly on every marked test approach. The new bay introduces a decision that depends on two observations. **The camera tells the robot where the deck is. Payload telemetry tells it whether it is carrying a load.** The simulator enforces a depot rule that makes the deck faster when empty and the shared lane faster when loaded. The training target comes from driving both paths and measuring how long each took. At decision time, the model sees only observations available before the fork. [Original experiment](validation/warehouse-energy/mission-learning/v2/README.md) · [Training examples and measurements](validation/warehouse-energy/mission-learning/v3/README.md#what-the-model-learned-from-earlier-trips)

```mermaid
flowchart TD
    trips["Drive both sides, empty and loaded"] --> labels["Join pre-entry observation to measured crossing times"]
    labels --> train["OpenShift AI adapt pipeline"]
    parent["Registered v1 weights and earlier bay examples"] --> train
    train --> release["Select, calibrate and register v3"]
    release --> endpoints["Serve v3 from the registered checkpoint"]
    endpoints --> live["Drive the four demo deliveries"]
    heldout["Reserved deck and original-style recordings"] --> test["OpenShift AI test pipeline scores frozen choices"]
    release --> test
    test --> replay["Scorecard and delivery replay"]
    live --> replay
```

| Stage | What the operator runs and what it produces |
| --- | --- |
| Collect and label | `transfer_deck.py collect adapt` drives both paths from matched starts at each payload. `build_deck_dataset.py adapt` pairs each path’s waypoints with the **same pre-entry camera and telemetry observation**. The label is the measured crossing time minus the median clear-passage time for that side and payload. [Dataset builder](../scripts/warehouse-energy/build_deck_dataset.py) |
| Fit and calibrate | Starting from v1, the large-data training run fitted the bay predictor to **8,192 examples**: 8,000 new traversals across 2,000 layouts, 96 earlier bay examples and 96 original deck examples. It kept the image encoder and aisle predictor fixed. Another 250 layouts selected the checkpoint (epoch 60); a separate 250 calibrated its upper time estimate. [Synthetic data benchmark](warehouse-mission-synthetic-data-research.md) |
| Register and serve | OpenShift AI training run `4c019ea5-7538-4b49-8b82-d48c0d355b70` produced the v3 checkpoint (registry version ID 9). The robot client checked the checkpoint, dataset and preprocessing identity on every response during the rerun. |
| Test on later missions | The 9 December evaluation scored the frozen models and programmed rule using reserved recordings of both paths. The four full deliveries on 10 December separately show what RMF, Nav2 and the wheel controller did with the served predictions. |

## Did the improvement hold on other layouts?

The held-out scorecard uses 24 deck layouts with one empty and one loaded approach each. The robot drove both paths for each approach, giving **96 measured traversals for 48 decisions**. Each model scored the same approaches using its allowed inputs. The camera-only model used images and depth for each candidate path. The telemetry-only model used numeric robot state and candidate waypoints. A correct choice was the path with the shorter measured crossing time. [Evaluation protocol](../config/warehouse-energy/mission-transfer-deck-v3.json)

| Model or rule | Faster path chosen | Mean bay time |
| --- | ---: | ---: |
| Original v1 with camera and telemetry | 21 / 48 | 76.4 s |
| Fine-tuned v3 with camera and telemetry | 48 / 48 | 58.8 s |
| Fine-tuned with camera alone | 23 / 48 | 75.2 s |
| Fine-tuned with telemetry alone | 24 / 48 | 72.7 s |
| Programmed depot rule using camera and payload | 48 / 48 | 58.8 s |

The paired mean saving was **17.6 s per crossing** (95% interval **15.7–19.8 s**, keeping both payloads from each layout together). On loaded approaches, v1 chose the faster path **4 of 24** times and v3 chose it **24 of 24** times. Both versions chose correctly on all 24 approaches across 12 original-style layouts. V3 passed all three release criteria: at least 5 seconds of mean saving, a positive lower confidence bound and at most 2 seconds of mean slowdown on original-style bays. [Retrieve the evaluation scorecard](validation/warehouse-energy/mission-learning/review-20261210/README.md#build-the-offline-replay)

**Scope of the claim.** The programmed rule matched v3 when given the depot policy in advance. Fine-tuning learned the same local decision from mission outcomes. The measured benefit is bay crossing time in a simulator with enforced speed limits. The replay reports modeled energy for each complete delivery; estimating warehouse energy savings would require metered trips on physical robots.

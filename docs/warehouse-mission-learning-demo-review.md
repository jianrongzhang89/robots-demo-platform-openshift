# Improving warehouse robot routes with Red Hat OpenShift and OpenShift AI

## Executive summary

**A robot learned when a shortcut was worth taking.** In a simulated warehouse, an empty robot crossed a loading bay **20.56 seconds sooner** after fine-tuning. With a 0.5 kg load, the same model avoided the shortcut and kept the faster route for that payload. The robot used its camera to locate the transfer deck and payload telemetry to decide whether to take it.

For fleet managers, the opportunity is to use completed deliveries to improve the next shift. **Red Hat OpenShift** runs the robotics services and gives operations teams a repeatable way to test changes. **Red Hat OpenShift AI** lets teams train a model on mission recordings, compare it with the current version and track which model guided each delivery.

[Watch the four deliveries](#watch-the-robot-make-the-decision) · [Explore the architecture](#demo-architecture) · [Run the demo](#run-a-live-delivery)

### What the demo measured

| Measure | Baseline v1 | Fine-tuned v3 | Operational meaning |
| --- | ---: | ---: | --- |
| Empty robot crossing the bay | 69.334 s | 48.774 s | Taking the deck cut crossing time by 29.7%. |
| Empty robot completing the delivery | 199.392 s | 179.806 s | The complete trip took 19.59 s less, a 9.8% reduction. |
| Loaded robot crossing the bay | 69.000 s | 69.002 s | Both versions chose the shared lane. |
| Faster path chosen on 24 previously unseen layouts | 21 of 48 | 48 of 48 | The model adapted its route to the layout and payload. |

The timing rows come from [four simulated deliveries on December 14](validation/warehouse-energy/mission-learning/federated-20261214/README.md). The last row comes from a [separate evaluation](validation/warehouse-energy/mission-learning/v3/README.md) that measured both paths for each layout and payload. A programmed rule with advance knowledge of the depot policy also scored 48 of 48. The model learned that decision from earlier trips.

### Business value for fleet operators

| Fleet management priority | What the demo shows | How customers could use it |
| --- | --- | --- |
| Test changes before committing fleet capacity | OpenShift runs the Gazebo simulator, Open-RMF dispatcher and Nav2 planner in separate pods connected through Zenoh. | Replay the same warehouse conditions to compare releases before scheduling physical robot trials. |
| Diagnose missed delivery targets | The demo saves dispatch decisions, planned paths, actual motion and synchronized simulation timestamps. | Identify whether a delay arose during task assignment, route planning or travel, and focus improvement work there. |
| Adapt to changing site conditions | OpenShift AI pipelines use camera data, payload and measured travel times to fine-tune and evaluate the route predictor. | Test whether a model trained on one set of missions improves performance on new layouts before sharing it across a fleet. |
| Control model rollouts | OpenShift AI records model lineage and serves versions separately. The robot verifies each response and can fall back to local planning. | Trace a decision to the model that made it, compare versions side by side and keep a fallback available during service interruptions. |

### What the time saving could mean at fleet scale

Suppose **100 robots** each make **50 deliveries per day** and half encounter a crossing where they save 20.56 seconds. Across 2,500 qualifying trips, that would free about **14.3 robot-hours per day** at the bay, or **5,211 robot-hours over 365 operating days**.

This example estimates time at one crossing. The demo used one simulated robot. Whether customers can turn that time into more deliveries depends on demand, congestion, charging and other bottlenecks. A site pilot should measure completed deliveries per shift, queue time and metered energy per delivery before estimating financial returns.

## Watch the robot make the decision

[Open the December 14 replay](validation/warehouse-energy/mission-learning/federated-20261214/replay.html) in a browser. It works offline. The blue transfer deck is on the left and the shared lane is on the right. The replay clock starts at bay entry.

1. Select **Empty** and press **Play**. V1 takes the shared lane. V3 takes the deck and clears the bay about 21 seconds sooner.
2. Select **0.5 kg**. The deck stays in place, but v3 now predicts **52.8 s** of extra time on the deck versus **24.0 s** in the shared lane. Both versions take the shared lane.

## Demo architecture

The live demo runs Gazebo, Open-RMF and Nav2 in separate OpenShift pods. A fourth pod routes Zenoh traffic between their local ROS 2 domains. Each of the three robotics pods publishes a local clock derived from the same simulation timestamps. [All three clocks agreed at the end of every delivery.](validation/warehouse-energy/mission-learning/federated-20261214/README.md)

The robot sends observations to an OpenShift AI model endpoint at two points in each delivery. Open-RMF coordinates the aisle itinerary, Nav2 plans the path around the pallet, and the wheel controller drives it in Gazebo. Training runs separately on data from completed trips.

```mermaid
flowchart TB
    pipeline["OpenShift AI Pipelines"] <-->|datasets and checkpoints| store[("MinIO object storage")]
    pipeline -.->|release records lineage| registry["OpenShift AI Model Registry"]
    store -->|weights| serving["KServe endpoints for v1 and v3"]
    registry -.->|model identity| serving
    subgraph sim["Gazebo pod · ROS domain 84"]
        runner["Mission runner"] <-->|sensors and wheel commands| robot["Simulated warehouse robot"]
    end
    serving <-->|HTTPS requests and forecasts| runner
    runner <-->|stamped pose, commands and results| router["Zenoh router pod"]
    router <-->|pose, dispatch and waypoints| rmf["Open-RMF pod · domain 85"]
    router <-->|pose, advisory costs and path| nav["Nav2 pod · domain 86"]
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

**Run a new delivery** with the [federated launcher](../scripts/warehouse-energy/README.md#federated-warehouse-deliveries). Each run starts with fresh TF buffers. Gazebo publishes a timestamped pose through Zenoh, and each pod derives its local ROS clock from that stream. The runner verifies clock convergence before it accepts the recording.

**To reproduce the original single-worker recording**, follow the [checkpoint-pinned worker and replay commands](validation/warehouse-energy/mission-learning/review-20261210/README.md#reproduce). The large-data v3 used a separate private KServe endpoint; the shared v3 endpoint still serves the earlier checkpoint. The [replay builder](../scripts/warehouse-energy/build_deck_replay.py) verifies both decisions on each trip, checks the RMF waypoints, and compares the Nav2 path with the driven trajectory.

## Fine-tune the model from earlier missions

**Which model is in the replay?** The December 14 replay uses the shared v3 model (`v3-03ee97eea27f`). The training details and scorecard below describe the [December 10 single-worker experiment](validation/warehouse-energy/mission-learning/review-20261210/README.md), which used a larger training set and a separate v3 model (`v3-f06b9ff1f114`). Both runs used the same v1 baseline (`v1-6a31e8c79a00`).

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

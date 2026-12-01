# Can a robot learn which path to take from earlier missions?

**Proposed demo for review.** Use the transfer-deck demo to show how OpenShift AI can fine-tune a robot’s local navigation model from recorded camera frames, payload telemetry and crossing times. In Gazebo, fine-tuning cut mean bay crossing time from **76.4 to 58.8 seconds** across 24 new layouts. The paired saving was **17.6 seconds per crossing** (95% interval 15.7–19.8). [Paired scorecard](validation/warehouse-energy/mission-learning/v3/evaluation/scorecard.json)

## Watch the robot make the decision

The replay is a self-contained HTML file. It plays four recorded deliveries on the first test layout, with the blue transfer deck to the left of the pallet and the shared lane to the right. It works offline. On macOS, run this from the repository root to open it in your browser. [Interactive replay](validation/warehouse-energy/mission-learning/v3/replay.html)

```sh
open docs/validation/warehouse-energy/mission-learning/v3/replay.html
```

1. Select **Empty** and press **Play**. The original model (v1) sends the robot right and it crosses in **68.5 s**. The fine-tuned model (v3) sends it left across the deck and it crosses in **48.2 s**.
2. Select **0.5 kg**. The deck is in the same place. V3 now predicts **52.1 s** of extra travel time on the deck and **24.0 s** in the shared lane, relative to a clear passage. Both versions take the shared lane and cross in about **69 s**. This example shows both a choice that fine-tuning improved and one v1 already made correctly. [Recorded predictions, driven paths and times](validation/warehouse-energy/mission-learning/v3/deliveries.json)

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

**To generate a new replay**, start with the two deployed endpoints, a prepared simulation worker, and the identities file for those versions. Prepare `/work` with the simulator bundle and `/work/live/libMissionCart.so` using the worker setup below. From the repository root on your workstation, copy the identities file to the prepared worker. [Worker setup](validation/warehouse-energy/mission-learning/v1-motion/README.md#reproduce) · [Simulator bundle](validation/warehouse-energy/mission-learning/v3/raw-archives.json) · [Published model identities](validation/warehouse-energy/mission-learning/v3/identities.json)

```sh
oc cp -n warehouse-energy docs/validation/warehouse-energy/mission-learning/v3/identities.json \
  mission-motion-worker:/work/identities.json
```

In a Bash shell on that worker, run the four deliveries sequentially. Each delivery needs a fresh output directory.

```sh
cd /work
source /opt/ros/jazzy/setup.bash
source /opt/rmf_demos_ws/install/setup.bash
for version in v1 v3; do
  python3 scripts/warehouse-energy/transfer_deck.py drive "$version" 0 identities.json \
    --rtf 4 --output "/work/live/p0-$version" || exit 1
  python3 scripts/warehouse-energy/transfer_deck.py drive "$version" 0.5 identities.json \
    --rtf 4 --output "/work/live/p1-$version" || exit 1
done
```

The replay builder checks the returned Nav2 path against the driven trajectory, verifies the RMF waypoints and model identities, then embeds the camera frame and time-aligned positions in HTML. From the repository root on your workstation, copy the recordings from the worker and build the replay for the published v1/v3 pair. The command uses the pod name in the worker manifest. For a newly trained version, supply its identities file and its own evaluation scorecard. [Replay builder](../scripts/warehouse-energy/build_deck_replay.py)

```sh
evidence=docs/validation/warehouse-energy/mission-learning/v3
run_dir=docs/validation/warehouse-energy/mission-learning/runtime/review
mkdir -p "$run_dir/replay"
oc cp -n warehouse-energy mission-motion-worker:/work/live "$run_dir/live"
python3 scripts/warehouse-energy/build_deck_replay.py \
  "$run_dir/live" "$evidence/identities.json" "$evidence/evaluation/scorecard.json" "$run_dir/replay"
open "$run_dir/replay/replay.html"
```

## Fine-tune the model from earlier missions

In the original warehouse, an orange marker identified the slow side, and v1 already chose correctly on every marked test approach. The new bay introduces a decision that depends on two observations. **The camera tells the robot where the deck is. Payload telemetry tells it whether it is carrying a load.** The simulator enforces a depot rule that makes the deck faster when empty and the shared lane faster when loaded. The training target comes from driving both paths and measuring how long each took. At decision time, the model sees only observations available before the fork. [Original experiment](validation/warehouse-energy/mission-learning/v2/README.md) · [Training examples and measurements](validation/warehouse-energy/mission-learning/v3/README.md#what-the-model-learned-from-earlier-trips)

```mermaid
flowchart TD
    trips["Drive both sides, empty and loaded"] --> labels["Join pre-entry observation to measured crossing times"]
    labels --> train["OpenShift AI adapt pipeline"]
    parent["Registered v1 weights and earlier bay examples"] --> train
    train --> release["Select, calibrate and register v3"]
    release --> endpoints["Deploy v3 and check it against the local checkpoint"]
    endpoints --> live["Drive the four demo deliveries"]
    release --> later["Collect fresh deck and original-style layouts"]
    later --> test["OpenShift AI test pipeline scores frozen choices"]
    test --> replay["Scorecard and delivery replay"]
    live --> replay
```

| Stage | What the operator runs and what it produces |
| --- | --- |
| Collect and label | `transfer_deck.py collect adapt` drives both paths from matched starts at each payload. `build_deck_dataset.py adapt` pairs each path’s waypoints with the **same pre-entry camera and telemetry observation**. The label is the measured crossing time minus the median clear-passage time for that side and payload. [Dataset builder](../scripts/warehouse-energy/build_deck_dataset.py) |
| Fit and calibrate | `release_deck.py submit adapt` stages the datasets in MinIO and starts the training pipeline. Starting from v1, it tunes the two layers that predict bay time using 96 new traversals plus 96 earlier bay examples. It keeps the image encoder and aisle predictor fixed. Eight separate layouts select the checkpoint and 20 more calibrate its upper time estimate. Camera-only and telemetry-only models use the same splits. [Fitting code](../apps/mission-learning/deck_model.py) · [Training record](validation/warehouse-energy/mission-learning/v3/fit.json) |
| Register and serve | After the pipeline succeeds, `release_deck.py retrieve adapt` verifies the outputs and registers v3. `render_serving.py --version v3` generates its KServe deployment. The robot client sends the same 16 validation observations to each endpoint and compares the responses with its corresponding local checkpoint. [Registry record](validation/warehouse-energy/mission-learning/v3/registry-readback.json) · [Endpoint comparison](validation/warehouse-energy/mission-learning/v3/shadow.json) |
| Test on later missions | After registration, `transfer_deck.py collect test` and `build_deck_dataset.py test` prepare 24 fresh transfer-deck layouts and 12 original-style layouts. `release_deck.py submit test` scores the frozen models and programmed rule against both measured paths. `release_deck.py retrieve test` downloads the per-decision results and scorecard. The four full deliveries supply the separate check that model advice changed the path the robot actually drove. [Evaluation run](validation/warehouse-energy/mission-learning/v3/evaluation/run.json) · [Full reproduction commands and prerequisites](validation/warehouse-energy/mission-learning/v3/README.md#reproduce) |

## Did the improvement hold on other layouts?

Each of the 24 new layouts had one empty and one loaded approach. The robot drove both paths for each approach, giving **96 measured traversals for 48 decisions**. Each model scored the same approaches using its allowed inputs. The camera-only model used images and depth for each candidate path. The telemetry-only model used numeric robot state and candidate waypoints. A correct choice was the path with the shorter measured crossing time. The confidence interval groups both payloads from each layout together. [Evaluation protocol](../config/warehouse-energy/mission-transfer-deck-v3.json) · [Per-decision evidence](validation/warehouse-energy/mission-learning/v3/evaluation/decisions.jsonl)

| Model or rule | Faster path chosen | Mean bay time |
| --- | ---: | ---: |
| Original v1 with camera and telemetry | 21 / 48 | 76.4 s |
| Fine-tuned v3 with camera and telemetry | 48 / 48 | 58.8 s |
| Fine-tuned with camera alone | 22 / 48 | 72.9 s |
| Fine-tuned with telemetry alone | 24 / 48 | 72.8 s |
| Programmed depot rule using camera and payload | 48 / 48 | 58.8 s |

The largest gain came on loaded approaches, where v1 chose the faster path **4 of 24** times and v3 chose it **24 of 24** times. The protocol required a mean saving of at least 5 seconds, a positive lower confidence bound and at most 2 seconds of mean slowdown on original-style bays. V3 met all three criteria. On 12 fresh original-style layouts, both versions chose correctly on all 24 approaches. [Results by payload](validation/warehouse-energy/mission-learning/v3/qualification.json) · [Evaluation and release checks](validation/warehouse-energy/mission-learning/v3/evaluation/scorecard.json)

**Scope of the claim.** The programmed rule matched v3 when given the depot policy in advance. What the demo establishes is that fine-tuning can learn the same local decision from mission outcomes. The measured benefit is bay crossing time in a simulator with enforced speed limits. The experiment tuned only the bay predictor. The replay reports modeled energy for each complete delivery. Estimating warehouse energy savings would require metered trips on physical robots. [Methods, limitations and reproduction instructions](validation/warehouse-energy/mission-learning/v3/README.md)

# V1 closed-loop warehouse qualification

**The registered v1 model changed both the aisle taken at dispatch and the path driven around the pallet.** On 30 November 2026, OpenShift AI served `warehouse-mission-cost / v1-6a31e8c79a00` from a private KServe InferenceService. A robot pod sent decision-time camera frames and telemetry, RMF dispatched the selected route, and Nav2 planned the bay path. The independent audit reconstructed the traveled aisle and side from Gazebo poses. [Deployment identity](deployment.json) · [Closed-loop scorecard](scorecard.json) · [Registered checkpoint](../v1/registry-readback.json)

![Gazebo pose traces showing the direct and bypass aisles and both driven sides of the pallet](driven-paths.png)

## Matched deliveries

| Traffic and marked slow side | Decision source | Aisle driven | Time stopped at crossings | Bay side driven | Bay traversal | Delivery energy |
| --- | --- | --- | ---: | --- | ---: | ---: |
| Quiet, left | Served v1 | Direct | 0.0 s | Right | 45.8 s | 0.492 modeled Wh |
| Sustained, left | Served v1 | Bypass | 0.0 s | Right | 45.3 s | 0.634 modeled Wh |
| Sustained, left | Endpoint unavailable | Direct | 74.9 s | Right | 44.8 s | 0.696 modeled Wh |
| Quiet, right | Served v1 | Direct | 0.0 s | Left | 45.2 s | 0.492 modeled Wh |
| Quiet, right | Endpoint unavailable | Direct | 0.0 s | Right | 77.3 s | 0.580 modeled Wh |

Under sustained traffic, v1 forecast 68.3 seconds of direct-aisle waiting and chose the bypass. The local rule forecast 11.3 seconds and chose the direct aisle. The bypass used **0.063 fewer modeled Wh** in that matched delivery. With the slow zone on the right and quiet traffic, both controllers took the direct aisle. V1 forecast 1.8 extra seconds for the left side and 44.7 for the right. Its left-side passage finished **32.1 seconds sooner** than the geometric fallback’s right-side passage. These are individual simulated comparisons. The frozen later-shift experiment will estimate repeatability and test the effect of fine-tuning. [Per-run predictions, RMF waypoints, timings and artifact hashes](scorecard.json)

## What was exercised

- **Endpoint parity and latency.** A robot service account called the authenticated KServe endpoint with all 72 early-validation requests. The largest difference from the offline predictions was 0.000023 s. Warm client latency, including input packing, TLS, inference and response checks, was 95 ms median, 101 ms p95 and 134 ms maximum. The project target is 250 ms p95 and the decision deadline is 1,000 ms. [Measured requests](endpoint-parity.json) · [Project targets](../../../../../config/warehouse-energy/fixture-v1.json)
- **Dispatch and bay planning.** At dispatch, the adapter checks the response identity, capture time and calibrated bounds. It applies the same deadline and charger-reserve checks to the served forecast and the local queue rule. The charger calculation budgets a return along the bypass. The robot drives the outbound delivery. At bay entry, both candidate footprints are scored from the same RGB-D observation. A second Nav2 static layer applies bounded, nonlethal costs to surveyed free cells. The robot’s wheel controller follows the path returned by Nav2’s `ComputePathToPose` action and enforces the depot speed and crossing rules. [Client and selector](../../../../../scripts/warehouse-energy/mission_client.py) · [RMF and Nav2 integration](../../../../../scripts/warehouse-energy/mission_navigation.py)
- **Fallback, expiry and recovery.** A refused connection, stale camera frames, a delayed response and a mismatched model version each invoked the local queue rule and geometric bay planning. The delayed test used a loopback responder that withheld its reply past the robot’s real one-second timeout. The stale-frame test changed the input timestamps. The identity test called the real endpoint with a mismatched client pin. With served advice, 328 free cells changed in each tested bay map. The layer cleared after its 1.5-second wall-clock lifetime. Checks confirmed that occupied cells were preserved and the global costmap returned to its original geometry. The robot finished the accepted path. Restoring the correct endpoint and version reproduced the sustained-traffic bypass and right-side choice. [Fault and recovery results](scorecard.json)
- **Controls and acquisition history.** Two scripted forecasts on the same quiet, left-marked fixture forced opposite dispatch and bay preferences and produced opposite driven paths. All 11 qualifying deliveries met the 900-second deadline and the 20% reserve check. The lowest measured state of charge was 76.8%. All passed the cart separation audit and the minimum measured pallet clearance was 0.127 m beyond the robot envelope. Three earlier integration attempts aborted at bay entry when ROS rejected an integer goal coordinate. Converting the coordinate to a float fixed serialization. All three attempts and their logs are preserved alongside the completed runs. [Attempt ledger and raw archives](archives.json) · [Published evidence objects](evidence.json)

## Reproduce

The endpoint uses the training image pinned by digest. Its initialization container fetches the registered checkpoint from the project bucket and verifies its SHA-256. The inference process checks the weights and preprocessing digest before reporting ready. KServe’s TLS proxy authorizes the robot service account, and the ingress policy limits access to labeled client pods in the project. The renderer reads the v1 release and registry receipts. [Serving renderer](../../../../../apps/mission-learning/render_serving.py) · [Red Hat OpenShift AI model serving](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html/deploying_models/index)

From the repository root, deploy the release and create an isolated simulation worker in the existing project. The worker manifest includes its scoped simulator-image pull permission.

```sh
python3 apps/mission-learning/render_serving.py | oc apply -f -
oc wait -n warehouse-energy --for=condition=Ready isvc/warehouse-mission-v1 --timeout=10m
oc apply -f config/warehouse-energy/mission-motion-worker.yaml
oc wait -n warehouse-energy --for=condition=Ready pod/mission-motion-worker --timeout=5m
```

For a replay of this acquisition, extract `robot-source.tar.gz` into the worker’s `/work`. It contains the qualified telemetry plugin and repository-relative inputs. For the additional right-side outage control, replace the runner with `right-runner.py` from the archived update. To run the current sources, copy `scripts/warehouse-energy/`, the mission-learning and mission-serving fixture JSON files, and the baseline warehouse world into the same repository-relative paths under `/work`. Build the telemetry plugin as described in the runtime setup. [Source and raw archive locations](archives.json) · [Runtime setup](../../../../../scripts/warehouse-energy/README.md#runtime-isolation)

Inside the worker, build the cart plugin once in the parent directory of the runs. Each invocation creates a fresh output directory and starts the isolated RMF dispatcher, fleet adapter, Nav2 planner and Gazebo world. Set a separate ROS domain and Gazebo partition for concurrent runs. The runner’s `--help` lists the served, scripted and fault scenarios.

```sh
cd /work
source /opt/ros/jazzy/setup.bash
source /opt/rmf_demos_ws/install/setup.bash
export ROS_LOCALHOST_ONLY=1 ROS_DOMAIN_ID=86 GZ_PARTITION=mission_qualification
mkdir -p /work/motion
PYTHONPATH="scripts/warehouse-energy:$PYTHONPATH" python3 -c \
  'from pathlib import Path; from run_mission_learning import compile_cart; compile_cart(Path("/work/motion"))'
python3 scripts/warehouse-energy/run_mission_motion.py sustained-left /work/motion/sustained-left-01 --rtf 5
```

To regenerate the full scorecard, extract the three worker archives into separate directories, then expose each successful scenario directory directly under one raw root. The auditor expects names of the form `<scenario>-NN`. It rechecks outcomes, RMF requests and reached waypoints, the Nav2 path, the driven trajectory, fallback sources, costmap expiry and camera-derived examples. The optional plot requires Matplotlib.

```sh
python3 scripts/warehouse-energy/audit_mission_motion.py RAW_ROOT \
  docs/validation/warehouse-energy/mission-learning/v1-motion/endpoint-parity.json \
  scorecard.json --plot driven-paths.png
```

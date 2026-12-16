# Warehouse mission learning · first milestone

On 30 November 2026 the pinned warehouse Gazebo runtime on OpenShift completed **four forced-choice traversals and six controls** with seed 17 and a 0.50 kg payload. Both comparisons changed winner when the scene changed. Each recording contains the camera pixels and vehicle state available before the decision, plus the independent pose and energy traces used to label the outcome. The archive passed the audit inside the pod and again after transfer to the development machine. [Scorecard and artifact hashes](scorecard.json) · [Implementation plan](../../../warehouse-mission-learning-demo-plan.md#6-implementation-plan)

## Recorded decisions

The subsequent multi-schedule pilot repeated these decisions across 15 traffic schedules, two payloads and five bay layouts. It supplies the first dataset index and the frozen collection budget for training. [Pilot report](pilot/README.md)

The v1 training run used 552 further traversals. OpenShift AI registered the calibrated checkpoint for later adaptation and preserved its training, validation and calibration lineage. [V1 results and reproduction instructions](v1/README.md)

The subsequent adaptation run registered v2 and evaluated both versions on 876 reserved simulated traversals. V1 retained both decisions under the frozen release criteria. [Fine-tuning, live deliveries and held-out results](v2/README.md)

The transfer-deck extension qualified v3 for a new local navigation decision. Fine-tuning on prior camera frames and robot telemetry reduced mean bay time by 17.6 seconds across 24 new layouts. [Original v3 qualification](v3/README.md) · [10 December demo and replay instructions for the large-data v3 checkpoint](review-20261210/README.md)

The [small benchmark](small-benchmark/README.md) and [10,000-traversal benchmark](large-benchmark/README.md) compare CPU and GPU training. The [9 December replay and evaluation](large-demo-20261209/README.md) document the large-data checkpoint used again on 10 December. The [14 December federated replay](federated-20261214/README.md) uses the original shared v3 checkpoint.

| Conditions at dispatch | Direct wait | Direct modeled Wh | Bypass modeled Wh | Lower-energy aisle |
| --- | ---: | ---: | ---: | --- |
| Both crossings clear | 0.0 s | 0.484 | 0.625 | Direct by 0.141 Wh |
| Busy cart schedule | 121.9 s | 0.823 | 0.625 | Bypass by 0.198 Wh |

Both aisles started at the same simulation time and used the left path through the clear bay. Under busy traffic the direct robot stopped at the first crossing. The second cart cleared before the robot reached it. The shared bay extends the original proposed layout, giving nominal centerline lengths of 16.80 m and 20.80 m. These two traffic conditions bracket a change in the winning aisle. Locating the crossover more precisely requires intermediate waits.

| Conditions at bay entry | Left traversal | Right traversal | Faster side |
| --- | ---: | ---: | --- |
| Clear bay | 46.1 s | 46.2 s | Within 0.2 s |
| Slow zone on right | 46.0 s | 89.8 s | Left by 43.9 s |
| Slow zone on left | 89.0 s | 46.1 s | Right by 42.9 s |

These six bay traversals reset the robot to the common approach. Their entry clocks spanned 0.10 simulated seconds. The controller applied the depot speed limit from the robot's measured location. In the straight section beside the pallet, the trace shows about 0.035 m/s in the marked zone and 0.10 m/s on the other side. The slow side added 43.6 s on the right and 42.9 s on the left relative to its own clear traversal.

![Recorded decision-time images from the fixed camera and from the robot, with matching depth views](decision-frames.png)

The first column shows the fixed camera 0.25 s before dispatch. The other columns show the marked side and its corresponding depth before the paths diverge, taken from the separate matched bay runs. The display maps depth to grayscale. The archive retains the original float32 ranges in metres, including out-of-range values.

## What the audit verifies

- **Decision inputs.** Each dispatch has a short fixed-camera RGB clip. Each bay entry has synchronized onboard RGB and depth exposures. The recorder also saves calibration, simulation timestamps, vehicle pose and pack telemetry. The auditor rejects post-decision or stale frames, reconstructs the optical transform from the camera mount and measured pose, and checks the marker against each bay scene.
- **Outcomes.** Measured poses identify the aisle and side the robot drove. Cart positions and stationary robot poses corroborate the crossing hold. The auditor recomputes bay time from entry and arrival and integrates wheel power plus the assumed 10 W auxiliary load over the delivery window. The independently integrated energy agrees with the cumulative meter within 0.000001 Wh on every run.
- **Scope.** A bounded waypoint controller forced both alternatives in Gazebo. These results qualify the fixture and labels for subsequent training. They cover one schedule seed, one payload and modeled battery energy. Model training, RMF dispatch integration and learned Nav2 path selection are later milestones.

## Reproduce or inspect

Use the repository-relative layout in the pinned warehouse qualification pod with the existing telemetry plugin at `/work/libWarehouseTelemetry.so`. The command builds the cart plugin and starts a fresh Gazebo partition per traversal. Run from the repository root and choose fresh output directories for each acquisition. [Runtime and telemetry build instructions](../../../../scripts/warehouse-energy/README.md#runtime-isolation)

```sh
python3 scripts/warehouse-energy/run_mission_learning.py smoke --seed 17 --output runs/mission-learning/smoke-17
python3 scripts/warehouse-energy/run_mission_learning.py controls --seed 17 --output runs/mission-learning/controls-17
python3 scripts/warehouse-energy/mission_audit.py runs/mission-learning/smoke-17 --controls runs/mission-learning/controls-17
```

The last command also runs offline with Python, NumPy, Pillow and PyYAML. In this workspace the 8,833,579-byte archive and extracted series are under `docs/validation/warehouse-energy/mission-learning/runtime/`, which follows the repository's raw-evidence storage convention. The archive SHA-256 is `eb88dcd7ad7b6ac075f4b8698ceb9481d8f66902eb6aa0428966a9c1bdbaec20`. The copy in the qualification pod is under `/work/mission-learning-m1-qualified/` for the lifetime of that pod. [Evidence storage convention](../README.md)

Within each series, open `manifest.json` for attempt status and artifact digests and `label-audit.json` for the measurements. Within a mission, `examples.json` lists the ordered PNG and NPY frame files, timestamps, transforms, numeric inputs and separate outcomes. Recompute the measurements from `events.json`, `pose.csv`, `cart-*.csv` and `energy.csv`. The cross-series audit writes both clear-adjusted bay labels and the aisle comparison to `smoke-17/comparison.json`. [Audit implementation](../../../../scripts/warehouse-energy/mission_audit.py)

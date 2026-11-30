# Fine-tuning route and bay decisions from earlier missions

**Release decision · retain v1 for dispatch and bay navigation.** OpenShift AI trained and served a traceable update from earlier mission recordings. On untouched later shifts, v2 changed six dispatches. Four used less modeled energy and two used more. Both versions picked the faster side of every marked bay. Neither decision reached its prespecified promotion threshold. [Release decision](release-decision.json) · [Held-out scorecard](evaluation/scorecard.json) · [Per-pair forecasts and outcomes](evaluation/paired-predictions.jsonl)

![Recorded camera views, executed routes and paired later-shift gains](comparison.png)

## Held-out decisions

| Later-shift measure | Frozen v1 | Fine-tuned v2 | Mean gain, v1 minus v2 (paired 95% interval) | Required gain |
| --- | ---: | ---: | ---: | ---: |
| Route regret across 108 pairs, 54 schedules | 0.001519 modeled Wh | 0.001192 modeled Wh | 0.000326 Wh (−0.001001 to 0.001866) | 0.025 Wh |
| Bay time across 56 marked pairs, 28 layouts | 46.10 s | 46.10 s | 0.00 s (0.00 to 0.00) | 5.00 s |

V1 already chose the cheaper route on 95 of 108 pairs and the faster side on 56 of 56 marked pairs. Even a perfect later-shift dispatch policy could recover only v1's mean regret of 0.001519 modeled Wh on this workload. All six changed dispatches occurred in intermittent traffic. For example, on schedule `traffic-1000352`, taking the direct aisle saved about 0.030 modeled Wh for both payloads. On `traffic-1000365`, v2 switched the loaded robot to the bypass and consumed an extra 0.036 modeled Wh. These measured alternatives explain how useful and costly changes nearly canceled. The early-condition check covered 60 schedules and 42 layouts. The dispatch gain was 0.000164 modeled Wh and marked-bay time was unchanged. Both met the regression tolerances. [Scorecard and grouped intervals](evaluation/scorecard.json) · [Paired outcomes](evaluation/paired-predictions.jsonl)

| Later-shift policy | Mean route regret (modeled Wh) | Mean marked-bay time |
| --- | ---: | ---: |
| V2, camera and telemetry | 0.00119 | 46.10 s |
| Heads-only update | 0.00198 | 46.10 s |
| Camera-only update | 0.00198 | 46.10 s |
| Telemetry-only update | 0.05437 | 65.99 s |
| Local queue or shortest route | 0.05437 | — |
| Earliest arrival using the v2 wait forecast | 0.00119 | — |
| Visible-marker rule | — | 46.10 s |
| Geometric Nav2 | — | 66.20 s |

Camera inputs helped on this fixture. Compared with telemetry alone, v2 reduced route regret by **0.05318 modeled Wh** (95% interval 0.04553 to 0.06110) and marked-bay time by **19.89 s** (18.86 to 20.94). The visible-marker rule also found the faster side on every marked pair. Geometric Nav2 planned the right side on all 210 recorded bay-entry poses across the later and regression blocks. Clear-bay controls are scored separately. The later clear controls showed a 0.034 s mean gain with an interval spanning zero. V2 used 8.51% less modeled energy and finished 8.62% sooner than always taking the direct aisle. Earliest arrival with the same forecasts chose the same route on every dispatch, so the energy comparison reflects avoided delay. [All policies and clear controls](evaluation/scorecard.json) · [Geometric planner comparison](evaluation/geometric-baseline.json) · [Raw Nav2 plans](evaluation/geometric-plans.json)

All 876 evaluation traversals completed on their first attempt. The later block contained 384 traversals and the reserved early-condition block contained 492. The first began at 20:32:29 UTC, after the training pipeline completed at 20:32:21 UTC on 30 November 2026. All passed the cart-footprint, pallet-clearance, reserve and deadline audits. Minimum observed state of charge was 76.3% and minimum pallet clearance beyond the robot envelope was 0.133 m. The v2 upper bound covered all 54 later dispatch schedules and 25 of 28 marked bay layouts. That observed bay coverage was 89.3% against the nominal 95%. The reported Wh values are modeled from simulated wheel torque, speed and auxiliary power. Field savings would require physical pack measurements. [Held-out attempt audit](evaluation/attempts-summary.json) · [Evaluation pipeline receipt](evaluation/run.json) · [Raw archives](evaluation/raw-archives.json)

A separate CPU process reloaded the released models and replayed all 438 pairs. It reproduced all 3,294 policy actions, measured costs and grouped intervals from the OpenShift AI evaluation. Across candidates, the largest difference in a forecast or upper bound was 0.00128 s. [Independent replay](evaluation/independent-replay.json)

## How a driven mission became a training example

In adaptation pair `traffic-1000120-p0-clear`, the registered v1 saw a fixed-camera clip and crossing telemetry at dispatch and chose the bypass. The robot then drove the direct aisle under the same cart schedule and payload. The measured crossing holds on that second trip totaled **68.670 s**. The training row joins the first trip’s observation to that measured direct-route wait. For bay pair `scene-1000145-p0-left`, v1 chose the right side from onboard RGB-D and approach telemetry. Its observed passage took 0.428 s less than the corresponding clear right-side run. The signed target preserves that small simulator variation. Each trace identifies the input frames, alternative outcomes, serving request, dataset bundle and training run. [Two label traces](label-traces.json) · [Acquisition archives](raw-archives.json)

The 20 Gazebo workers completed 552 adaptation traversals. On the 108 training pairs, v1 drove the first arm and the robot drove the alternative with the same external conditions. V1 selected the bypass on 44 of 60 dispatch decisions and the right side on 31 of 48 bay decisions. The 96 development and 240 calibration traversals used forced, matched actions. Nine additional training attempts stopped when the response exceeded the robot’s 1.5-second simulation-time freshness limit. All nine were retained and retried. The trace audit found zero observed cart, pallet or reserve violations and zero deadline misses across the 561 attempts. [Attempt audit](attempts-summary.json) · [Audited dataset](dataset.json)

## Registered candidate

OpenShift AI run `20d9cb21-0e76-4342-92e5-5c5305c7d7a7` completed validation, fitting, calibration and registration. The Model Registry assigned version ID 5 to `v2-c7c0788cc81c` under the same registered model as v1. All four arms started from identical v1 tensors. The selected v2 checkpoint changed the last encoder block and both heads, and retained the earlier encoder digest. The heads-only arm retained the entire encoder. [Registered parent and child](registry-readback.json) · [Training histories and tensor digests](fit-v2.json) · [Checkpoint release](release.json)

| Candidate | Selected epoch | Development dispatch MAE | Development bay MAE |
| --- | ---: | ---: | ---: |
| Camera and telemetry, final block tuned | 8 | 17.10 s | 1.49 s |
| Camera and telemetry, heads only | 1 | 8.54 s | 1.50 s |
| Telemetry only | 12 | 55.18 s | 14.83 s |
| Camera only | 4 | 13.33 s | 3.87 s |

For v2, the separate calibration stage set upper offsets of 44.776 s for crossing waits and 5.151 s for bay traversal penalties. Development MAE measures forecast error. The held-out comparison measures what the subsequent route or path choice actually cost. [Calibration by candidate](bounds-v2.json)

## Training and release protocol

The OpenShift AI Pipeline loads the registered v1 checkpoint by SHA-256. It mixes 156 early-training examples with 156 adaptation-training examples. Both prediction heads and the final ResNet-18 block can change. The earlier encoder blocks and the vehicle energy calculation stay fixed. Three comparison models use the same data and optimizer schedule. One updates only the heads, one uses camera inputs, and one uses telemetry. The bay vision arm uses RGB and depth projected onto the candidate footprints. Every arm uses the robot's ordinary geometric safety controls. Development missions select an epoch. A separate set of 24 schedules and 24 layouts calibrates upper prediction bounds. The registered candidate and all three comparisons freeze before later-shift or regression acquisition starts. [Frozen protocol](../../../../../config/warehouse-energy/mission-adaptation-v2.json) · [OpenShift AI pipeline](pipeline.yaml) · [Run receipt](run.json)

Dispatch is evaluated by regret in modeled Wh, the difference between the chosen aisle and the cheaper of two driven alternatives. The bay measure is entry-to-arrival time on marked layouts. Each model scores both candidate footprints on the same pre-divergence observation. Clear layouts are reported separately. The paired intervals resample entire traffic schedules within a regime or entire bay layouts. A release requires a gain of 0.025 modeled Wh or 5 s on the corresponding decision, a positive lower 95% bound, acceptable early-shift regression, and passing physical constraints. [Frozen groups and release gates](../pilot/split-manifest.json)

## Serving qualification

Before v2 could influence a delivery, the robot service account submitted identical observations to both authenticated KServe endpoints. Each version saw 24 dispatch observations and 24 bay approaches. The client compared every candidate's prediction and upper bound with a fresh CPU replay of the corresponding released checkpoint. The maximum discrepancy was 0.000107 s for v1 and 0.000096 s for v2. Client latency at p95 was 147 ms for v1 and 165 ms for v2, inside the 250 ms target. [Shadow requests and latency](shadow.json) · [Private service identities](deployment.json)

### What the robot drove

| Traffic and marked side | V1 route / bay side | V2 route / bay side | Local queue / geometric Nav2 | Bay time, v1 / v2 / geometric |
| --- | --- | --- | --- | --- |
| Quiet, left marked | Direct / right | Direct / right | Direct / right | 45.0 / 44.9 / 44.6 s |
| Intermittent, right marked | Direct / left | Direct / left | Direct / right | 45.1 / 44.9 / 91.5 s |
| Sustained, left marked | Bypass / right | Bypass / right | Direct / right | 44.9 / 45.1 / 44.8 s |

On the intermittent delivery, geometry alone led the robot through the right-side slow zone. Both served versions led Nav2 around the other side. On the sustained delivery, the local queue rule sent the robot through the crossings and used 0.808 modeled Wh. Both served versions chose the bypass and used 0.629 modeled Wh. All nine deliveries completed. RMF reached-waypoint receipts and recorded wheel motion confirmed both choices. A replay with the original robot client then recovered the registered v1 forecasts at dispatch and bay entry. [Driven paths, forecasts and timings](deliveries.json) · [Source and raw recordings](probe-archives.json) · [V1 replay](v1-replay.json)

## Reproduce the experiment

Use the existing `warehouse-energy` project with the registered v1 and authenticated robot client. Start from the immutable source archive and the matching telemetry plugin in the raw archive index. The simulator image, permissions, KServe deployment and v1 recovery procedure are described in the earlier qualification. Each worker has an isolated Gazebo partition per attempt. Set `I` to its zero-based shard index. Re-running the acquisition command validates saved successful receipts and resumes incomplete work. [Worker manifest](../../../../../config/warehouse-energy/mission-motion-worker.yaml) · [V1 setup](../v1-motion/README.md)

```sh
cd /work
python3 scripts/warehouse-energy/collect_adaptation.py adaptation \
  --shard "$I" --workers 20 --jobs 2 --rtf 6 --output "/work/adapt/shard-$I"
```

Copy each complete shard to a common raw directory. Run the independent exporter outside the simulator. With a project object-store port forward on 18736 and an authenticated `oc` session, submit the four-stage pipeline. Use a fresh output directory. The SDK environment needs KFP, kfp-kubernetes and boto3. The offline model tools also use CPU PyTorch, torchvision, Pillow and NumPy. [Dataset exporter](../../../../../scripts/warehouse-energy/build_v1_dataset.py) · [Stage and retrieve releases](../../../../../apps/mission-learning/release_v2.py)

```sh
python3 scripts/warehouse-energy/build_v1_dataset.py runs/adaptation \
  --series adaptation --output runs/adapt-dataset
python apps/mission-learning/release_v2.py submit adaptation \
  --dataset runs/adapt-dataset --output runs/v2 --endpoint http://127.0.0.1:18736
python apps/mission-learning/release_v2.py retrieve adaptation \
  --output runs/v2 --endpoint http://127.0.0.1:18736
```

After registration, issue the same worker command with `evaluation` and a fresh shard root. Build a separate dataset using `--series evaluation`. Submit and retrieve the evaluation pipeline with `--output runs/v2/evaluation` so it can verify the parent directory's frozen release. To replay the recorded release, use the checked-in manifests and weight digests. The serving renderer reads the verified evidence directory. The robot comparison script produces offline reference forecasts, shadows both endpoints on identical development frames and runs the three matched assignments by frozen index. The geometric replay asks Nav2 to plan from the recorded entry pose using each surveyed map. [Serving renderer](../../../../../apps/mission-learning/render_serving.py) · [Shadow and drive commands](../../../../../scripts/warehouse-energy/compare_mission_versions.py) · [Geometric Nav2 replay](../../../../../scripts/warehouse-energy/replay_geometric_nav2.py)

```sh
python apps/mission-learning/render_serving.py --version v2 --release-dir runs/v2 | oc apply -f -
oc wait -n warehouse-energy --for=condition=Ready isvc/warehouse-mission-v2 --timeout=12m
```

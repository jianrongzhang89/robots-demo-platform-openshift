# Warehouse mission-learning v1 baseline

**OpenShift AI trained, calibrated and registered the first model from earlier simulated missions on 30 November 2026.** The registered version is `warehouse-mission-cost / v1-6a31e8c79a00`. Dispatch predicts crossing wait from the fixed camera and telemetry. Bay navigation predicts the slowdown for each legal side from onboard RGB-D and approach telemetry. The checkpoint is the starting point for the adaptation experiment. [Pipeline run](run.json) · [Model Registry readback](registry-readback.json) · [Checkpoint and data lineage](release.json)

The subsequent serving qualification verified both decisions while the robot drove under RMF and Nav2. It includes matched service outages, model restoration, and measured endpoint latency. [Driven paths and outcomes](../v1-motion/README.md)

## What v1 decided in offline replay

| Early block | Decision | Mean absolute prediction error | Correct decisive choices | Mean excess cost over the better measured action, all pairs |
| --- | --- | ---: | ---: | ---: |
| Validation | Direct aisle or bypass | 9.33 s | 20 of 20 | 0.00050 modeled Wh |
| Validation | Left or right in bay | 2.37 s | 16 of 16 | 0.054 s |
| Calibration | Direct aisle or bypass | 8.70 s | 42 of 44 | 0.00081 modeled Wh |
| Calibration | Left or right in bay | 3.12 s | 48 of 48 | 0.044 s |

Validation selected epoch 10 for dispatch and 15 for the bay. Calibration used separate traffic schedules and bay layouts. A decisive pair differed by more than 0.01 modeled Wh at dispatch or 1 second at the bay. The mean excess cost includes ties and near-ties. Each decision was scored against forced alternatives recorded under matched conditions. [Validation results](fit.json) · [Calibration results](calibration.json) · [Calibration predictions per candidate](calibration-predictions.json)

The direct route’s energy advantage at a clear crossing disappears after about 51 seconds at a 10 W powered stop. V1’s calibrated upper bound adds **41.74 s** to its predicted wait. A point estimate close to the crossover therefore leaves substantial uncertainty about which route saves energy. The corresponding upper offset for a bay candidate is **6.10 s**. The later comparison will test whether updating v1 with new missions improves these decisions under a changed traffic mix and new appearances. [Train-only route references](fit.json) · [Calibration bounds](calibration.json) · [Frozen release gates](../pilot/split-manifest.json)

## Recorded missions

| Early block | Traffic schedules | Bay layouts | Forced traversals | Dispatch examples | Bay candidate examples |
| --- | ---: | ---: | ---: | ---: | ---: |
| Train | 30 | 16 | 216 | 60 | 96 |
| Select training epoch | 12 | 8 | 96 | 24 | 48 |
| Calibrate upper bounds | 24 | 24 | 240 | 48 | 144 |

Ten OpenShift workers completed all 552 Gazebo traversals on their first attempt. Collection took 19.1 elapsed minutes and 5.40 aggregate simulation-worker hours. The independent raw-data audit reconstructed 420 supervised examples with 4,261 unique RGB or depth frames. The 114 schedule and layout identifiers are disjoint across these three blocks. [Dataset manifest](dataset.json) · [Raw archive locations and hashes](raw-archives.json)

## How the robot uses a recording

At dispatch, the model sees two fixed-camera exposures taken before departure. It projects the known crossing locations into each image and combines the two crossings’ visual features with occupancy, elapsed time in each crossing state, payload, robot speed and state of charge. Its output is the expected wait on the direct aisle. Offline scoring converts that wait to modeled Wh using the powered-stop and clear-route measurements from the training block. Each label comes from the subsequent stops on a forced direct trip. The matched bypass trip supplies a comparison cost. [Shared preprocessing](../../../../../apps/mission-learning/model.py) · [Label assembly](../../../../../scripts/warehouse-energy/build_mission_examples.py)

At the bay, the same encoder processes onboard RGB crops around one candidate side at a time. The model also receives depth measurements over the projected region, waypoint geometry and entry telemetry. It predicts the extra seconds for that candidate relative to a clear traversal of the same side. Each candidate comes from its own forced traversal, starting from matched pose, speed and clock. A pair's measured left and right traversal times determine which choice was faster. [Recorder and timing audit](../../../../../scripts/warehouse-energy/mission_audit.py)

The pipeline starts from ImageNet weights, freezes the ResNet-18 encoder and fits two regression heads. It selects each head's training epoch on early validation error, then calibrates the selected checkpoint on separate groups. Calibration uses the largest underprediction within each traffic schedule or bay layout. The one-sided 95% offset is the 24th ordered residual across 24 groups per task. The intended coverage concerns a new group drawn under comparable conditions. [Training and calibration](../../../../../apps/mission-learning/train.py) · [Torchvision ResNet-18](https://docs.pytorch.org/vision/stable/models/generated/torchvision.models.resnet18.html)

## Trace a training label and verify the checkpoint

Training shard 0 contains `scene-1000031-p0-left-left-try001`. At 21.664 s the robot had its onboard approach recording and the waypoint geometry for the left side. Its later passage took **30.488 s longer** than the same side’s clear reference, `scene-1000031-p0-clear-left-try001`. The early-training bundle links those two attempts to the candidate’s camera frames and target. The fit stage records that bundle’s dataset digest, and the registered checkpoint links back to the run. [Acquisition archives](raw-archives.json) · [Training bundle digest](dataset.json) · [Pipeline run and stage times](run.json) · [Release manifest](release.json)

The encoder tensors had the same SHA-256 before and after fitting. Both heads’ regression weights changed. After registration, a fresh CPU process loaded the downloaded checkpoint and replayed all 72 validation requests from their pixels and telemetry. Its largest difference from the pipeline prediction was **0.000123 s** (rounded up). The artifact URI and SHA-256 also matched a separate authenticated read from the registry. Registration succeeded on retry after the registry’s network policy was updated to admit the project’s pipeline pods. [Weight hashes](fit.json) · [Checkpoint replay](checkpoint-replay.json) · [Registry readback](registry-readback.json)

## Reproduce the release

The archive manifest records the acquisition source, ten raw shard archives and their object-store locations. The simulation image digest was `sha256:46042806035753067de14010aff4eb5d2c63e929f7c5a93e1c139311ee06c99e`. To collect new attempts in the pinned Gazebo runtime, use the frozen split manifest and run the command below on each worker, setting `SHARD` from 0 through 9. Each worker needs the warehouse telemetry plugin and an isolated work directory. To replay the original acquisition, download the acquisition source and all ten shard archives into the same raw root, verify the published SHA-256 values, and extract the shard archives there. For a fresh collection, archive each shard directory and the matching acquisition source before submission. [Raw archives](raw-archives.json) · [Frozen assignments](../pilot/split-manifest.json) · [Gazebo setup](../../../../../scripts/warehouse-energy/README.md#runtime-isolation)

```sh
python3 scripts/warehouse-energy/mission_early.py --workers 10 --shard "$SHARD" \
  --jobs 2 --rtf 6 --output "runs/v1-early/shard-$SHARD"
python3 scripts/warehouse-energy/build_v1_dataset.py runs/v1-early --output runs/v1-dataset
```

The builder verifies footage, power, poses, driven actions and labels against the archived attempts. It writes a bundle per block. The pipeline checks those bundles against the frozen assignment before training. The fit stage reads training and validation examples. Only the calibration stage fits offsets on the calibration bundle. [Dataset builder](../../../../../scripts/warehouse-energy/build_v1_dataset.py) · [Pipeline stages](../../../../../apps/mission-learning/pipeline_task.py)

The `warehouse-energy` project hosts the pipeline server and the private `warehouse-missions` bucket. The model registry is `warehouse-mission-registry` in `rhoai-model-registries`. For a fresh installation, create a project-owned `mission-artifact-store` Secret with generated `accesskey` and `secretkey` values, grant the collector service account pull access to the simulator image, and apply the service manifests. The release command uses the authenticated `oc` session. The submitting environment used Python 3.12, KFP and kfp-kubernetes 2.16.1, and boto3. [OpenShift AI resources](../../../../../apps/mission-learning/openshift-ai.yaml) · [OpenShift AI Pipelines](https://docs.redhat.com/en/documentation/red_hat_openshift_ai_self-managed/3.5/html/working_with_ai_pipelines/index)

Forward the project object store in a separate terminal with `oc port-forward -n warehouse-energy svc/minio-mission 18734:9000`. Download the public encoder weights, submit to a fresh output directory, and retrieve the registered release after the run succeeds. The retrieval command verifies the checkpoint against the pipeline release manifest. Replay uses PyTorch, torchvision, Pillow and NumPy. [Public encoder weights](https://download.pytorch.org/models/resnet18-f37072fd.pth) · [Release script](../../../../../apps/mission-learning/release_v1.py)

```sh
python apps/mission-learning/release_v1.py submit --dataset runs/v1-dataset \
  --raw runs/v1-early --weights resnet18-f37072fd.pth \
  --endpoint http://127.0.0.1:18734 --output runs/v1-evidence
python apps/mission-learning/release_v1.py retrieve --endpoint http://127.0.0.1:18734 \
  --output runs/v1-evidence --checkpoints runs/v1-release
python apps/mission-learning/replay_v1.py --release runs/v1-evidence \
  --checkpoint runs/v1-release/v1.pt --bundle runs/v1-dataset/early_validation/inputs.zip \
  --output runs/v1-evidence/checkpoint-replay.json
```

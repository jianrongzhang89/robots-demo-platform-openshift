# Physical AI demo platform on OpenShift

**Proposal for review · Updated 16 December 2026**

**Proposed repository** `physical-ai-demo-platform-openshift`

## Decision requested

Approve a new repository with **one Helm library, three independently installable demo charts and one presenter command**. Keep model serving and training on separate release cycles. Start with the multi-floor hotel, then prove reuse with the single-floor hotel and the warehouse.

**Release requirement.** A developer with a fresh clone, a supported OpenShift environment and the documented upstream inputs must be able to build every demo image, publish to their own registry and run all three demos. The test must work without the original cluster, its image streams, a developer's personal registry, private research storage or a second checkout. The first milestone includes rebuilding and deploying the patrol **and its SAM3 service**.

A presenter should be able to select a demo, see whether the cluster is ready, stage the scene, start a monitored run and leave with a replay or an audited result. A platform team should be able to update a model or move the demo to another cluster without editing the robot code. All three demonstrations use Gazebo simulation. The proposal makes no physical-robot or production qualification claim.

[Demo analysis](#what-exists-today) · [Architecture](#recommended-architecture) · [Rebuilding the images](#rebuilding-the-images) · [Presenter workflow](#presenter-experience) · [Model lifecycle](#openshift-ai-lifecycle) · [Migration tests](#migration-and-acceptance) · [Review choices](#review-choices)

### Three customer questions

| Demo | What the presenter shows | What the customer can verify |
| --- | --- | --- |
| `hotel-mat` | Can a robot avoid a visual feature that geometry alone misses? Show the red mat, the segmentation mask, the global plan and the actual path to the far side. | OpenShift AI serves perception independently of the robot. Nav2 uses the result while local motion checks stay in control. |
| `hotel-patrol` | Can the same perception service support a building-wide task? Dispatch one Open-RMF patrol from L1 to L3 through Lift2 and back. | OpenShift runs the simulator, navigation and building integration together. The same model changes the L1 route before and after the lift ride. |
| `warehouse-deck` | Can completed deliveries improve the next route? Compare baseline and fine-tuned predictions with an empty robot and a 0.5 kg payload. | OpenShift AI connects mission data, training, registration and live predictions. The replay links each route and crossing time to the exact checkpoint used. |

**Scope assumption for review.** The second hotel demo is the [audited Phase 8 multi-floor patrol](validation/semantic-navigation/phase-8-demo/README.md). It has a complete served-inference, RMF and Nav2 run. The branch also contains a [single-floor RMF variant](../scripts/semantic-navigation/phase8-demo/README.md) and a [Fleet Copilot](../apps/fleet-copilot/README.md). Keep those as possible extensions. For the warehouse, use the transfer-deck mission-learning workflow, which includes both fine-tuning and served inference.

## What exists today

The hotel branch [`rmf-hotel-world-openshift-ai-research` at `18fb0ce4`](https://github.com/jianrongzhang89/robots-demo-platform-openshift/tree/18fb0ce4436cb3cab5b1bee557022d4c3035df69) is an ancestor of [`robot-energy-optimization-research` at `a11ffa23`](https://github.com/jianrongzhang89/robots-demo-platform-openshift/tree/a11ffa233b461e26c83b7bb87d11bc830320f725). The later commit retains the hotel charts and semantic navigation code unchanged. Use the later commit as the reference for the original demos. Import the [subsequent benchmark changes](../apps/mission-learning/benchmark_small.py) separately to preserve the models’ original training identities.

### 1. Hotel red-mat avoidance

The [served demonstration](semantic-navigation-openshift-ai-demo.md) uses a guarded Gazebo/Nav2 fixture, a private Zenoh router and a separate ROS perception adapter. The adapter sends RGB to SAM3 over mutual TLS, matches the mask to depth and capture-time transforms, and publishes semantic observations. Nav2 marks the mat at cost 254 in the **global** costmap. The local controller uses geometric obstacles. The guard and watchdog check freshness and motion. This run uses a direct navigation goal without RMF dispatch.

In [run 24](validation/semantic-navigation/openshift-ai/S5/navigation-demo-on-24/report.md) the robot stopped 0.087 m from the goal. The broader [G5 acceptance record](validation/semantic-navigation/openshift-ai/S5/gate-result.json) remains **HOLD**. Keep the [earlier baseline, detour and camera-loss experiments](../demo/semantic-navigation-demo.md) as separately labeled comparisons. A new served baseline or fault demonstration needs its own validation.

**Migration issue.** The [launcher](../scripts/semantic-navigation/run_g5_navigation_demo.py) creates resources, temporarily deletes a rendering reservation and restores it from archived JSON. Its [preflight](../scripts/semantic-navigation/preflight_g5.py) checks unrelated lab workloads. Replace these dependencies with a capacity check and release-owned resources. Preserve the operator start gate, timing checks, label relay, independent pose check and fail-closed behavior.

### 2. Hotel multi-floor patrol

The [Phase 8 chart](../helm/phase8-multilevel-demo/) runs Gazebo, Open-RMF, Nav2 and lift integration in one pod with the SAM3 adapter as a second container. ROS uses local Cyclone DDS. **This audited path needs no Zenoh router.** Open-RMF owns the itinerary and cancellation. Its adapter issues the Nav2 goals, coordinates cabin support and switches maps. After a floor change the robot must localize and rebuild semantic observations.

The [November 13 sign-off](validation/semantic-navigation/phase-8/phase8-demo-signoff-20261110.md) reports 0.625 m minimum mat clearance and 0.019 m final distance from spawn. These are observations from one run. Preserve the [independent audit](../demo/phase8_multilevel_audit.py) as the acceptance test.

**Migration issue.** The chart uses fixed names, a namespace value, a cluster registry and scripts embedded in a ConfigMap. Rendering with a different Helm namespace still produced resources in `semantic-navigation`. Extract the working templates first, move executable code into versioned images and keep the launch parameters, maps, lift behavior and audit together. A distributed patrol would require a separate validation effort.

### 3. Warehouse learning and delivery

The [federated launcher](../scripts/warehouse-energy/run_federated_mission.py) creates fresh Gazebo, RMF, Nav2 and Zenoh router pods **per delivery**. The Gazebo runner requests an aisle forecast at dispatch and a bay forecast before the fork. RMF coordinates waypoints. A bounded, expiring cost biases the Nav2 path around the pallet. The runner's wheel controller drives the path. Camera data, TF and Nav2 actions stay local. Only stamped state and role-specific commands, results and status cross Zenoh.

In the [December 14 federated replay](validation/warehouse-energy/mission-learning/federated-20261214/README.md), the empty robot switched from the shared lane to the deck, cutting simulated bay time from 69.334 s to 48.774 s. Both loaded runs took the shared lane in about 69 s. This is a **20.56 s saving at the bay** on one layout. Use the [held-out comparison including the programmed rule](warehouse-mission-learning-demo-review.md#did-the-improvement-hold-on-other-layouts) when discussing generalization.

**Migration issue.** The launcher bundles source in a ConfigMap and compiles two Gazebo plugins during startup. It also reads a [hotel world under the validation archive](../scripts/warehouse-energy/mission_scene.py) and a [hotel DDS file](../config/cyclonedds/hotel-nav2-rmf.xml). Promote these inputs to versioned assets and prebuild the plugins. Preserve the fresh simulation clock, scoped cleanup and [replay checks](../scripts/warehouse-energy/build_deck_replay.py).

## Recommended architecture

Share deployment mechanics and tested software. Keep each demo's ROS graph, inference contract, motion policy and evidence rules explicit. A single chart with independent RMF, Zenoh, lift and training switches would permit untested combinations. Three complete copies would repeat the same identity, networking and lifecycle fixes.

```mermaid
flowchart TB
    CLI["Presenter CLI · select, check, stage, run, collect"] --> H["Helm · one release per run"]
    LIB["physical-ai-common · template library"] -.-> H
    H -->|"select one"| A["hotel-mat · guarded Nav2 + Zenoh + adapter"]
    H --> B["hotel-patrol · RMF + Nav2 + lift + adapter"]
    H --> C["warehouse-deck · Gazebo + RMF + Nav2 + Zenoh"]
    A -->|"mTLS"| S["Shared SAM3 on KServe"]
    B -->|"mTLS"| S
    C -->|"service account"| W["Warehouse v1 and v3 on KServe"]
    C -->|"recordings"| D["Object storage"]
    D --> T["OpenShift AI pipelines · fit and evaluate"]
    T --> R["Model Registry"]
    R -->|"selected checkpoint"| W
```

### What to share

| Building block | Reuse | What stays specific |
| --- | --- | --- |
| OpenShift resources | Library helpers for names, labels, service accounts, restricted pod settings, probes, Services, optional TLS viewer Routes, policy and config checksums | Each application chart owns its workload kinds, containers, startup dependencies and resources. |
| Robotics runtime | Patrol and warehouse currently use the **same** image digest `460428060357…`. Use the recorded behavior to test a rebuilt ROS 2 Jazzy/Gazebo/Nav2/RMF base. | Preserve the guarded mat instrumentation. Hotel lift assets and warehouse plugins belong in separate derived images. |
| Perception | The two hotels use the same SAM3 identity, adapter digest `20ea4f5e6bc3…`, RGB-D contract and semantic costmap implementation. Share one pinned service and common configuration fragments. | Mat uses a remote adapter and guard. Patrol uses a sidecar and floor-specific memory resets. Keep freshness rules in the tested profiles. |
| Transport | Mat and warehouse pin the same Zenoh router and ROS 2 DDS bridge digests. Share their templates, loopback DDS setup, private DNS and policy helpers. | Mat carries compressed camera, timing and semantic streams. Warehouse carries mission messages. Separate topic lists, port settings and routers per run. Patrol uses local DDS. |
| Serving and evidence | Standardize endpoint references, identity checks, run IDs, status, logs, artifact indexing and cleanup. | Retain separate SAM3 and warehouse clients, credentials, response validation, failure behavior and domain-specific audits. |

Keep the [older multi-robot chart](../helm/multi-robot-demo/) as a source of useful templates and examples. Its federated hotel baseline differs from the audited Phase 8 deployment. Do not make it a mandatory dependency.

### Repository and release ownership

```text
physical-ai-demo-platform-openshift/
├── charts/
│   ├── physical-ai-common/        # Helm library, versioned and pinned in Chart.lock
│   ├── hotel-mat/                 # guarded fixture, adapter, router, viewer
│   ├── hotel-patrol/              # multi-floor Deployment, adapter, viewer
│   ├── warehouse-deck/            # per-delivery workers, bridges and router
│   ├── model-serving/             # one release per SAM3 or warehouse endpoint
│   └── warehouse-learning/        # optional pipeline and dataset infrastructure
├── sites/                         # example project mappings, storage, scheduling, access
├── releases/                      # image digests, model identities, asset hashes, scorecards
├── images/                        # build graph, Containerfiles, dependency locks and patches
├── components/                    # shared ROS packages, adapters, plugins and entrypoints
├── assets/                        # manifests, checksums and fetch or generation scripts
├── scenarios/                     # worlds, maps, task definitions, monitors and audits
├── pipelines/warehouse/           # collect, label, adapt, test, register and qualify
├── tools/demo                     # CLI and profile-specific run handlers
├── tests/                         # render, protocol, replay and live acceptance tests
└── docs/                          # installation, presenter guides and evidence summaries
```

| Lifetime | Owner | Install and removal boundary |
| --- | --- | --- |
| Cluster and site | Platform administrator | Provide OpenShift AI capabilities, projects, registry access, GPU scheduling, storage, certificates, cross-project grants and a registry for model metadata. Keep external resources outside demo releases. |
| Serving | Model owner | Presenters can reuse existing endpoints. On a clean site, install `model-serving` separately for SAM3, warehouse v1 and warehouse v3 as needed. Each release owns its runtime, inference service and network policy. Reference pre-staged weights and credentials. |
| Learning | ML engineer | Bind to an existing Data Science Pipelines application and object store, or provision the project resources with `warehouse-learning`. Retain data, registry records and checkpoints across demo resets. |
| One run | Presenter | Install one application release in a prepared project. A warehouse comparison creates four sequential releases with distinct run IDs. Collect results before removing each release. A reset always creates a new simulation epoch. |

Start with separate hotel runtime, hotel serving and warehouse projects. Keep warehouse clients and predictors in the same project initially to preserve the existing policy. Use `.Release.Namespace` and release-derived names throughout. Derive selectors, Gazebo partitions, service DNS and bridge destinations from the same run ID. The site maps project names to the SAM3 client certificate identity, allowed source namespace and serving policy. Changing a namespace must update all three.

### Configuration contract

Use chart defaults for the tested scenario, a versioned release file for immutable artifacts, a site overlay for cluster choices and generated run values for the requested experiment. Apply them in that order. Package chart dependencies so a presenter can install from a tagged release. Validate the merged values with `values.schema.json` in each chart and use explicit template checks for cross-field rules.

Example of the **proposed** hotel site overlay, with illustrative names only. The CLI selects the target namespace separately.

```yaml
serving:
  endpoint: https://sam3-mat-v1-tls.hotel-models.svc:8443
  clientTLSSecret: hotel-sam3-client
viewer:
  enabled: true
scheduling:
  renderer:
    nodeSelector:
      demo.example.org/render: "true"
```

The release file supplies the expected SAM3 deployment identity independently of the endpoint. Require digest-pinned images, matching credentials and a supported profile. Reject a missing hotel TLS reference, an unsupported warehouse payload or a checkpoint without its matching identity. Keep private keys, bearer tokens and object-store credentials out of Helm values, Git and result bundles.

For teams using Helm directly, the proposed equivalent of staging the patrol is shown below. The packaged chart includes its pinned library. The same values must work with `helm template` for offline inspection. A successful install leaves the robot idle for the application preflight.

```bash
helm install tour01 ./charts/hotel-patrol \
  --namespace hotel-demos \
  --values releases/reference/hotel-patrol.yaml \
  --values sites/lab/hotel-patrol.yaml \
  --wait --timeout 20m
```

## Rebuilding the images

The [image inventory](physical-ai-image-inventory.yaml) maps **ten existing image digests** to their consumers, source evidence and proposed build targets. It covers the selected demo workloads, serving, training and optional object storage. It records historical references for comparison. The new repository must generate its own release manifest from actual builds.

### Build coverage and migration work

| Proposed targets | Starting point | Required work before release |
| --- | --- | --- |
| `robotics-base` → `hotel-patrol`, `warehouse-worker` | [Phase 8 recipe](../Containerfile.hotel-nav2-rmf), [costmap fix](validation/semantic-navigation/phase-8/multilevel-recovery-fix-20261111/Containerfile), [worker launcher](../scripts/warehouse-energy/run_federated_mission.py) | Build from a pinned ROS base. Pin Gazebo, Nav2, RMF and the GUI source revision. Correct the malformed multi-file `COPY` at line 113 to place the four Phase 8 scripts in `/opt/ros2-demo/scripts/`. Enable `PHASE8_MULTILEVEL_SEMANTIC=1` for patrol and incorporate the tested costmap fix. Compile `MissionCart` and `WarehouseTelemetry` into the warehouse image against the matching Gazebo libraries. |
| `mat-guard`, `mat-camera`, `mat-viewer` | [Guard](../apps/semantic-safety/Containerfile), [console](../apps/semantic-safety/Containerfile.console), [costmap](../apps/semantic-costmap/Containerfile.phase6-console), [compressor](../scripts/semantic-navigation/Containerfile.native-compression), [viewer](../scripts/semantic-navigation/g5_demo_viewer.py) | Replace the sequence of internal and personal-registry parents with named source build stages. Preserve the simulator capture timing, Nav2 controller and smoother patches, TF changes, guard, contact audit, relay, observer and noVNC dependencies. Test which libraries load at runtime. The compressor and viewer currently use distinct simulator builds. |
| `sam3-adapter`, `sam3-server` | [CPU adapter](../apps/semantic-perception/Containerfile.cpu), [SAM3 dependency recipe](../apps/semantic-perception/Containerfile.phase3), [server](../apps/semantic-model-server/Containerfile) | Recreate the private `sam3-runtime` parent from the pinned SAM3 revision and locked Python, PyTorch and CUDA inputs. Keep the ROS adapter CPU-only. Generate the serving identity from the built server, shared modules and verified checkpoint. Test both hotel clients against that endpoint. |
| `warehouse-training`, `warehouse-serving` | [Training](../apps/mission-learning/v1_pipeline.py), [adaptation](../apps/mission-learning/deck_pipeline.py), [serving and restore](../apps/mission-learning/render_serving.py) | Package the versioned pipeline, preprocessing, restore and prediction code. Provide a rebuildable Python/PyTorch environment with locked dependencies. Keep the vendor runtime as an optional pinned base for entitled sites. Verify v1 and v3 predictions before accepting a replacement runtime. |
| `zenoh-router`, `zenoh-bridge`, `minio` | [Federation](../scripts/warehouse-energy/run_federated_mission.py), [optional object storage](../apps/mission-learning/openshift-ai.yaml) | Supply source builds from pinned upstream revisions, toolchains and dependency locks, including the ROS 2 DDS bridge. Test routing, clock behavior and artifact read/write. Allow verified upstream images or an existing S3 service for quicker installs. Exercise the source builds in release testing. |

The source-build requirement covers every container selected by the repository, including init containers, sidecars, Jobs, pipeline steps and test images. Document the supported OpenShift and OpenShift AI versions, operator-managed services, GPU drivers and upstream OS base images as prerequisites. Pin base images by digest and document how to obtain or mirror them. Rebuilding vendor platform software is outside this repository's scope.

### Source, artifact and identity rules

1. **Declare every build input.** Track each target's Containerfile, context, build arguments, parent targets, platforms and tests in `images/build.yaml`. Start with Linux AMD64, matching the [existing build](../Makefile). Lock source commits, submodules, patches, package repository snapshots, toolchain versions and Python wheel hashes. Keep the exact inputs available through documented upstream locations or a checksummed dependency bundle. Include the parser, launcher and build scripts used to assemble each context.
2. **Make data available separately.** Provide versioned download or generation instructions, checksums, sizes, access requirements and license information for maps, worlds, Gazebo models, SAM3 weights, warehouse checkpoints and training inputs. Generate assets from a clean cache. For restricted weights, document how developers obtain their own authorized copy and import it to a PVC or S3. For warehouse v1/v3, supply an accessible checkpoint bundle or a complete path from data collection through training. An archive on the original workstation cannot satisfy this requirement.
3. **Preserve reference behavior.** The training and preprocessing hashes for both December 14 warehouse models match `a11ffa23`. They differ after the GPU training changes at `a6a960d5`. Import the exact reference modules and protocol into a versioned directory in the new repository and test them against the recorded identities. Give retrained models their own identities and scorecards. Preserve the [source checks](../apps/mission-learning/render_serving.py) and [SAM3 validation](../apps/semantic-model-server/README.md) when replacing lab-specific paths and build lookups.
4. **Bind deployment to the build.** Resolve the dependency graph, build each shared parent once, push to the developer's registry and read back the published digests. Write a release directory containing the input lock, build provenance, software bill of materials, model identities and per-chart Helm values. Use these same digest references in KServe, pipeline definitions, Jobs, probes that check identity and launchers. Keep registry credentials and weight access tokens out of layers, logs and values.

### Developer workflow

These are proposed CLI commands for the new repository. The quick presenter path can consume a published release. The following path must work starting with an empty registry project and clean build cache.

```bash
export DEMO_SITE=sites/my-lab
export DEMO_REGISTRY=registry.example.org/my-team
export DEMO_RELEASE="$PWD/out/my-build"
./tools/demo doctor --all --build
./tools/demo assets fetch --all --verify
./tools/demo build --all --from-source --registry "$DEMO_REGISTRY" --output "$DEMO_RELEASE"
./tools/demo verify --release "$DEMO_RELEASE" --all
./tools/demo services up --release "$DEMO_RELEASE" --all
./tools/demo up hotel-patrol --run tour01
./tools/demo run tour01
./tools/demo down tour01
```

Provide a sample site directory and a setup guide covering registry login, builder resources, cluster permissions, storage, GPU placement, TLS and model access. Support a Podman build on a Linux host and an OpenShift build using the same contexts and locks. `doctor` must identify missing prerequisites before a long build. `verify` must inspect all rendered images, demonstrate that the destination can pull them and run image smoke tests. `services up` provisions the selected services and stages verified artifacts. Subsequent commands read `DEMO_RELEASE` and record its digest in the results.

**What counts as reproducible.** A deployment from a published release must use the exact published digests. Independent source builds must use the same locked inputs and pass the same functional and model checks. Record and explain digest differences between builds, including build metadata. Never reuse a prior image identity for changed content. A byte-for-byte reproducibility claim requires two independent builds with identical digests.

## Presenter experience

These commands describe the proposed interface. They are acceptance criteria for implementation.

```bash
export DEMO_SITE=sites/lab
./tools/demo doctor hotel-patrol
./tools/demo up hotel-patrol --run tour01
./tools/demo run tour01
./tools/demo down tour01

./tools/demo up hotel-mat --run mat01
./tools/demo run mat01
./tools/demo down mat01

./tools/demo compare warehouse-deck --models v1,v3 --payloads 0,0.5 --run bay01
```

1. **Check.** `doctor` checks the selected site's tools, permissions, APIs, image access, quota, storage, credential readiness and endpoint identity. Report the failing dependency and remedy. Repeat the required checks on `up` and `compare`. Inference-only runs should not depend on training services.
2. **Stage.** `up` renders and installs a fresh release. Wait for router reachability where applicable, then application readiness. Print the run ID, model identity, stationary checks and viewer URL. No Helm install, upgrade, readiness probe or test dispatches a goal.
3. **Run.** After scene review, `run` rechecks readiness and invokes the existing monitored trial. Preserve the guarded operator release for the mat. Only RMF dispatches the patrol. For warehouse, `compare` explicitly authorizes the four listed deliveries. Split worker startup from the current automatic drive command so a plain installation stays idle.
4. **Collect.** Write `runs/<id>/result.json`, resolved image and model identities, logs, telemetry, task IDs, audit output and viewer or replay artifacts. Report motion outcome, verified inference and cleanup separately. Warehouse comparisons generate a self-contained HTML replay after all four audits. Missing evidence precludes a pass.
5. **Recover.** A failed run never triggers automatic redispatch. On interruption, request profile-specific cancellation, confirm stop where possible and save diagnostics. `status` and `collect` can reconnect by run ID. If export fails, retain the release for recovery. `down` verifies ownership and removes only that run. Never delete shared models or displace another workload for GPU access.

Helm owns Kubernetes resources. The CLI uses Helm for installation and removal, and the existing Python logic for task execution, readiness and evidence. Remove duplicate resource creation from the launchers as each chart takes ownership. Use explicit readiness waits between processes where needed. For warehouse, establish router connectivity, transforms and action availability, then start simulation and require the first costmap before dispatch. Waiting for that costmap before starting the simulator caused a startup timeout in the original demo.

## OpenShift AI lifecycle

**Hotel.** Port the [SAM3 serving renderer](../helm/semantic-navigation/openshift-ai/render.py) and [adapter settings](../helm/semantic-navigation/openshift-ai/render_adapter.py) together. Keep the custom JSON prediction API, cluster-local HTTPS, mutual TLS, client policy and pinned deployment checks. The model has no motion interface. Mark a stale or mismatched response invalid. Preserve the guard's stop behavior for the mat and the patrol monitor's cancellation conditions. Initially schedule one live hotel demo at a time until concurrent inference latency is measured.

**Warehouse.** Ship a ready-to-present v1/v3 pair and a separate, reproducible fine-tuning path. Keep the [warehouse serving contract](../apps/mission-learning/render_serving.py), including service-account authorization. Only the Gazebo runner needs inference credentials. A late or incorrect prediction can trigger a local fallback. Record that delivery as degraded and exclude it from a successful AI comparison.

1. Collect both paths with matched starts and payloads, or load a versioned set of recorded missions. [Build labels](../scripts/warehouse-energy/build_deck_dataset.py) from measured crossings using observations available before the fork. Separate training, checkpoint selection, calibration and held-out layouts.
2. Use the [OpenShift AI pipeline](../apps/mission-learning/deck_pipeline.py) to adapt the v1 bay predictor while freezing the image encoder and aisle predictor. Record the parent, dataset, preprocessing, code digest and pipeline run. Use the [release tooling](../apps/mission-learning/release_deck.py) to retrieve and register the candidate.
3. Test frozen choices against v1 and the programmed rule on held-out layouts, check for regression on earlier bays and compare served predictions to checkpoint outputs. Install the candidate alongside v1. Require review before changing a demo's release file. Roll back by selecting the previous pinned bundle and starting a fresh run.
4. Bind the [December 14 identities](validation/warehouse-energy/mission-learning/v3/identities.json) to the [matching scorecard](validation/warehouse-energy/mission-learning/v3/evaluation/scorecard.json). The shared v3 is `v3-03ee97eea27f`. The [December 10 experiment](validation/warehouse-energy/mission-learning/review-20261210/README.md) used `v3-f06b9ff1f114` on a separate endpoint. Never select evidence by the alias `v3` alone.

### Capacity and portability

The current SAM3 predictor requests 3 CPUs, 12 GiB and one NVIDIA L40S GPU. The guarded red-mat simulator requests **another GPU** for rendering. The patrol pod requests 5 CPUs and 9 GiB including the adapter, plus the shared predictor if deployed locally. The warehouse predictors and deck adaptation pipeline specify CPU resources. Treat these as source settings. Measure minimum capacity, cold start, inference latency and simulation rate on the target cluster.

Use private services, per-run network rules and least-privilege accounts. Keep viewers optional and protect exposed Routes with site access controls. Use release-scoped selectors and test two simultaneous installations for cross-talk. Confirm artifact access, checkpoint distribution options and GPU availability in the first milestone. For disconnected sites, document how to export and import the built images, locked dependencies and approved assets with checksum verification.

## Migration and acceptance

| Order | Deliverable | Exit test |
| --- | --- | --- |
| 1. Prove portability | Build the robotics base, patrol, SAM3 adapter and predictor from a clean clone. Extract the minimal library and CLI. | Deploy the rebuilt images and freshly staged checkpoint to new projects. Pass stationary checks, dispatch and independently audit the complete L1 → L3 → L1 task. Remove and repeat without manually editing objects. |
| 2. Reuse hotel perception | Build the guard, camera, viewer and Zenoh targets. Add `hotel-mat` and reuse the patrol’s adapter and SAM3 release. | Use the same pinned predictor for both hotels in sequence. For the mat, verify live semantic costs, no trajectory overlap and a stationary pose clear of the far edge within 0.20 m of the goal. Test loss-of-perception stopping separately. Keep broader G5 status visible. |
| 3. Reuse federation | Port warehouse workers, the two predictors, fresh run handling and the replay builder. | For all four deliveries, require both decisions to be served, matching identities, RMF completion, path and driven-side agreement, expired advisory removal and identical final clocks. Reproduce the expected side change for the empty robot and shared lane for both loaded runs. |
| 4. Close the learning loop | Add optional [pipeline infrastructure](../apps/mission-learning/openshift-ai.yaml), dataset preparation, registration, evaluation and model promotion. | From recorded data, train and evaluate a new candidate, show lineage through a live prediction, then switch back to the previous pair. Record differences from the reference. |
| 5. Release for developers and presenters | Publish tagged source, build locks, charts, image and model manifests, example sites, runbooks and offline replays. | A second developer rebuilds every target on an independent site and runs all demos from the resulting release. A presenter repeats the demos from published digests. Uninstall leaves shared resources intact. |

**Image release gate.** Run the build twice on fresh workers with no original registry, cluster or workstation access. Test both supported builders. Fail if any build input is missing, any demo image is tag-only or a rendered or running workload uses an undeclared image. Inventory the actual containers, including injected platform containers, and distinguish declared platform prerequisites from demo images. Verify the running image IDs against the release for the target architecture. Test arbitrary OpenShift UIDs, plugin loading, ROS discovery, viewer startup, SAM3 inference, v1/v3 restore and pipeline execution. Save the passing audits for all three scenarios with the release before publishing. A cached build, a copied private image or a successful Helm render alone cannot pass this gate.

**Continuous checks.** On each change, lint and render every supported chart with two namespaces and release names. Reject invalid values, stale model bindings, broad bridge topic lists and source-tree dependencies. Compare normalized resources against the original renderers. Run the existing audit tests with positive and negative fixtures. Before tagging, exercise a live cancellation, a wrong model identity, a router interruption, an evidence export failure and a second clean run. Keep large recordings in artifact storage with checksums and link them from the release.

**Evidence used in this review.** Offline checks on committed snapshots passed Helm lint and template rendering for Phase 8, rendered the G4 adapter/router resources and all four warehouse combinations, and confirmed the shared digests and hotel model identity. The existing G5 endpoint, Phase 8 and warehouse federation test suites passed 31 tests in total. The live results above come from recorded runs. The image inventory and source review identify migration work. Independent rebuilds, a clean-site deployment and the proposed CLI remain unverified until implementation.

## Review choices

1. **Demo scope.** Confirm the single-floor served detour, the multi-floor RMF patrol and the federated transfer-deck comparison as the first three supported scenarios.
2. **Deployment boundary.** Approve separate application charts backed by a shared library, with model serving and learning managed independently. Retain the existing transport layout for each demo.
3. **Rebuild requirement.** Require a clean build and deployment of the patrol and SAM3 service first. Select a second site, independent registry and model distribution path for the full release test. Existing endpoints remain an option for presenters.

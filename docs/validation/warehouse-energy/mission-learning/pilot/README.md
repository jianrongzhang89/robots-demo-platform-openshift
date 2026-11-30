# Warehouse mission-learning pilot

**90 Gazebo traversals on OpenShift produced 60 supervised examples.** The robot took both aisles under 15 independent traffic schedules at 0 and 0.50 kg. It also took both sides of a pallet in five bay layouts with the slow zone set to left, right or clear. The camera recordings contain cues that distinguish decisions with different energy or travel-time outcomes. The pilot qualifies those inputs and labels for the next training milestone. [Dataset index](examples.jsonl) · [Paired measurements](pairs.jsonl) · [Machine-readable results](pilot-summary.json)

## What changed the better choice

| Traffic at dispatch | Matched aisle comparisons | Mean direct-aisle wait | Times the direct aisle used less energy | Mean direct minus bypass energy |
| --- | ---: | ---: | ---: | ---: |
| Quiet | 10 | 0.0 s | 10 of 10 | −0.141 modeled Wh |
| Intermittent | 10 | 49.0 s | 6 of 10 | −0.005 modeled Wh |
| Sustained | 10 | 103.9 s | 0 of 10 | +0.147 modeled Wh |

At both payloads, a clear direct trip cost about 0.484–0.485 Wh and a bypass trip about 0.626 Wh. With 10.0 W measured at a powered stop, **about 51 seconds of waiting erases the direct aisle’s advantage** in this fixture. Intermittent traffic is the most informative demo case because both aisles won under that regime. In the bay, moving the slow zone reversed the faster side in **all five layouts**. Taking the marked side cost **39.3 seconds** on average, with a between-layout standard deviation of 6.6 seconds.

![Schedule-level energy differences for the aisles and layout-level travel-time differences around the pallet](paired-outcomes.png)

**What the camera adds to this experiment.** Both crossings reported occupied at dispatch in every pilot schedule. The first cart’s measured width in the fixed-camera image ranged from 18 to 28 pixels. Width correlated with the subsequent direct-aisle wait across the 15 schedules (Pearson r = 0.968). The generator deliberately associates larger loads with longer service times and adds timing variation. This is a check that a pre-dispatch visual cue exists. Generalization and any gain from camera inputs require the later held-out model comparisons.

The occupancy-only baseline estimated wait using the median from other schedules at the same payload. Leaving out a short or long schedule moved that median across the 51 s crossover. It chose the more expensive aisle in all 30 comparisons and had a 43.2 s mean absolute wait error. For context, always taking the direct aisle won 16 comparisons and always taking the bypass won 14. The training comparison should include both fixed policies and the telemetry-only model. [Baseline results](pilot-summary.json)

## What the dataset contains

- **30 dispatch examples.** One example per schedule and payload uses the fixed-camera clip, crossing observations and robot telemetry available by dispatch. Its target is the wait measured on the direct trip. The matched bypass contributes its own modeled Wh to the decision comparison.
- **30 bay examples.** Each uses pre-divergence onboard RGB and depth, camera transforms, robot state and the candidate side’s waypoints. Its target is traversal seconds above the clear passage on the same side, in the same layout and at the same payload. Clear references have zero extra time by construction. Small negative differences on unmarked sides retain run-to-run variation.
- **91 acquisition attempts.** The auditor accepted 90. One bay run lost its final buffered cart positions during shutdown. Its successful retry supplied the label. Both attempts contribute to the measured acquisition cost. The cart writer now flushes each sample. A separate rerun of that condition passed with cart coverage through arrival. [Attempt ledger](attempts.jsonl) · [Archive manifest](archive-manifest.json)

The independent export checked raw hashes, actual payload mass, observed cart trajectories, driven paths, cutoff times, camera and power samples, and paired bay entry conditions. Rebuilding the first milestone with the same label calculations reproduced its two energy totals, crossing wait and two clear-adjusted bay labels. A negative test on a copy of an actual dispatch clip rejected a frame after the cutoff. Split validation also rejects a physical schedule or layout reused under another name or payload. A model should consume decoded pixels and the numeric fields under `inputs`. Acquisition paths, group IDs and paired outcomes are for lookup and evaluation.

## Collection budget and release decision

The pilot took **8.2 minutes elapsed** on five pods with up to two Gazebo processes per pod. It used **1.13 aggregate simulation-worker hours** and wrote **405 MiB** of attempt artifacts. Including the failed attempt, the observed cost per accepted mission was 56.8 worker-seconds for an aisle traversal and 22.4 for a bay traversal.

| Frozen block | Traffic schedules | Bay layouts | Forced traversals | Estimated worker-hours |
| --- | ---: | ---: | ---: | ---: |
| Early training | 30 | 16 | 216 | 2.49 |
| Early validation and calibration | 36 | 32 | 336 | 3.47 |
| Adaptation training | 30 | 16 | 216 | 2.49 |
| Adaptation validation and calibration | 36 | 32 | 336 | 3.47 |
| Early-condition regression | 60 | 42 | 492 | 5.35 |
| Later held-out evaluation | 54 | 28 | 384 | 4.45 |
| **Total** | **246** | **166** | **1,980** | **21.71** |

The forced-traversal budget is approximately **8.0 GiB** and **2.6 elapsed hours** at this pilot’s observed aggregate throughput. Training, model serving and additional closed-loop policy comparisons need separate resources. Validation and calibration each have their own groups. The pilot groups are reserved for design. Early traffic emphasizes quiet schedules, adaptation emphasizes sustained schedules, and the later comparison weights the three regimes equally. [Frozen group allocations and gates](split-manifest.json)

**Sizing assumptions.** For routing, average the paired energy difference across payloads within each schedule. The pooled within-regime standard deviation was 0.0464 Wh. For navigation, average the marked-side delay across the two marker placements within each layout. Use these forced-choice standard deviations as provisional estimates for a future paired policy comparison. The evaluation allocations target approximate 95% interval half-widths of 0.0125 Wh and 2.5 s using `n = (1.96 × SD / half-width)²`, rounded up to preserve the workload mix. The early regression panel targets 0.010 Wh and 2.0 s with its early traffic weights. Five schedules per regime and five layouts make these planning estimates provisional. The training allocations are initial learning-curve budgets.

To promote a decision, require a paired 95% interval supporting improvement on later groups and a point gain of at least **0.025 Wh in mean route regret** or **5 s in mean bay time**, respectively. Limit mean regression on the early panel to 0.010 Wh and 2 s and carry forward the reserve, clearance and collision gates. Route regret is the excess modeled Wh over the cheaper matched feasible aisle. The first collection block for v1 is the 216 early-training traversals. [Sizing implementation](../../../../../scripts/warehouse-energy/mission_sizing.py)

## Reproduce

Inside the pinned warehouse runtime with the telemetry plugin built, run each shard number 0 through 4 in its own output directory. The example below collects shard 0. Repeating the same command verifies completed attempts and resumes outstanding work. The frozen acquisition source and original shard archives are available in this workspace under `docs/validation/warehouse-energy/mission-learning/runtime/pilot-41000/`. [Runtime setup](../../../../../scripts/warehouse-energy/README.md#runtime-isolation) · [Archive checksums](archive-manifest.json)

```sh
python3 scripts/warehouse-energy/run_mission_learning.py collect \
  --first-seed 41000 --shard 0 --jobs 2 --rtf 5 --output runs/pilot-41000/shard-0
```

With all five shard directories under `runs/pilot-41000/`, rebuild the dataset offline. Frame paths in the dataset are relative to this raw root. The optional milestone argument points to the directory containing the earlier `smoke-17` and `controls-17` recordings beside their published scorecard in the parent directory.

```sh
python3 scripts/warehouse-energy/build_mission_examples.py runs/pilot-41000 \
  --output runs/pilot-dataset --milestone-root docs/validation/warehouse-energy/mission-learning/runtime
```

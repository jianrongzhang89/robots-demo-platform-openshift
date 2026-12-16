# Large warehouse fine-tuning benchmark

On 7 December 2026, eight CPU-only Gazebo workers generated **10,000 accepted traversals** for a transfer-deck experiment in **3 h 50 min**. The audited exports contain 8,000 training examples, 1,000 validation examples, and 1,000 calibration examples. In a matched training benchmark, one NVIDIA A10G took a median **146.63 s** to fit the large workload, compared with **286.87 s** on two PyTorch CPU threads: **1.96× faster**. [Protocol](protocol.json) · [Environment](environment.json) · [CPU timing](benchmarks/cpu-large.json) · [GPU timing](benchmarks/cuda-large.json)

## What one traversal means

A traversal is one simulated robot trip through one candidate route for a particular layout and payload. The left and right route trips for the same layout and payload form a matched pair. Thus each layout contributes four traversals: left and right with no added payload, then left and right with 0.5 kg.

## Dataset size and contents

The 2,500 independent layouts were split by layout, so no layout appears in more than one split. New training examples were combined with the existing earlier-bay and original-deck training examples for the fine-tune.

| Split | Layouts | Traversals / examples | Matched pairs | Bundle size | SHA-256 |
| --- | ---: | ---: | ---: | ---: | --- |
| Train | 2,000 | 8,000 | 4,000 | 333,889,690 bytes | `63185714b686495a612c785fd61a683c6f9e43fb0083e452a4e3c1bda9f2b708` |
| Validation | 250 | 1,000 | 500 | 41,753,295 bytes | `71bee9c85bdf8cd13ae743bbaac5d1b27ba768c38ecc76a696436e92e06822b6` |
| Calibration | 250 | 1,000 | 500 | 41,706,513 bytes | `941da67dda3e2dcd14dd6c5352cf0d9d3ce18594310d718dc9b7ed8d9957f35a` |
| **Total** | **2,500** | **10,000** | **5,000** | **417,349,498 bytes** | — |

The timed fit used **8,192 examples**: 8,000 new training examples, 96 earlier bay examples, and 96 original transfer-deck examples. It started from the registered v1 checkpoint used as v3's parent. The benchmark rebuilds the frozen ResNet-18 feature cache and fits the deck predictor; it does not update the encoder weights. Bundle hashes and parent checkpoint identity are recorded in each timing JSON. [Dataset manifest](dataset/dataset.json) · [Published inputs](published-inputs.json)

The data collector accepted all 10,000 planned traversals and reported no failed attempts. Sixteen interrupted `started` receipts were superseded by accepted retries during a worker restart. The exporter audited the raw data and produced the three bundles above. The eight raw shard archives total **6,059,972,257 bytes (5.64 GiB)**. [Raw shard inventory](raw-shards.json) records their original paths and checksums.

The three ZIP bundles and `receipts.json` are archived outside Git. The [dataset manifest](dataset/dataset.json) records the SHA-256 of each bundle and the receipts. The separate [published input list](published-inputs.json) covers the earlier reference data and weights.

## CPU and GPU training times

Each device ran one excluded warm-up followed by three timed repetitions. A repetition reads the same local bundles and v3 starting weights, preprocesses the images, builds the frozen image feature cache from scratch, fits the deck head, and writes a candidate checkpoint. CUDA was synchronized at timing boundaries. Held-out scoring, data collection, staging, and image pulls are outside the training timer.

| Device | Warm-up | Timed repetitions | Median (range) | Validation MAE | Selected epoch |
| --- | ---: | --- | ---: | ---: | ---: |
| CPU, 2 PyTorch threads | 286.84 s | 288.56, 283.93, 286.87 s | **286.87 s** (283.93–288.56) | 2.549 s | 10 |
| NVIDIA A10G, FP32 | 146.99 s | 146.85, 146.44, 146.63 s | **146.63 s** (146.44–146.85) | 2.570 s | 30 |

The large A10G run was **1.96× faster** by median end-to-end training time. Both used the same AMD EPYC 7R32 host, two PyTorch CPU threads, inputs, v1 parent checkpoint, protocol, and seed. TF32 was disabled. The CPU process hid CUDA; the GPU process asserted that the encoder and batch were on the A10G.

### Median stage timings in seconds

| Device | CPU preprocessing | Encoder | Whole feature phase | Head fitting |
| --- | ---: | ---: | ---: | ---: |
| CPU | 48.30 | 169.58 | 220.96 | 66.13 |
| A10G | 48.19 | 3.21 | 53.65 | 92.46 |

Preprocessing and encoder timing are nested inside the whole feature phase. Image preprocessing remained about 48 seconds on either device, and the small predictor fit took longer on the GPU in this run. The encoder benefit still lowered end-to-end training time by about half.

## Held-out scoring

Each device scored its own final repetition checkpoint outside the training timer. Both selected the faster path for every later and legacy pair. The calibration bound and timing errors vary between the two device-specific checkpoints.

| Split | CPU | A10G |
| --- | --- | --- |
| Calibration | 250 groups; 95% upper offset 8.347 s | 250 groups; 95% upper offset 9.791 s |
| Later layouts | 48/48 faster-path choices; MAE 2.128 s | 48/48 faster-path choices; MAE 2.275 s |
| Legacy layouts | 24/24 faster-path choices; MAE 4.592 s | 24/24 faster-path choices; MAE 2.402 s |

The CPU and GPU selected different epochs (10 and 30) and produced different calibration bounds. The identical path-choice counts are encouraging for this check, but a larger held-out set and repeated training seeds are needed to characterize model quality differences across devices.

## Data generation throughput

Eight Xeon Platinum 8375C workers each ran up to three Gazebo jobs, with a four-vCPU limit and target real-time factor six. Gazebo used CPU software rendering through llvmpipe (LLVM 20.1.2). The measured collection interval from the first accepted traversal start to the last accepted traversal completion was **13,825.35 seconds (3.84 elapsed hours)**. This is **2,603.9 accepted traversals per elapsed hour** at this worker count and workload, with **75.98 aggregate worker-hours** across individual traversals. Collection throughput excludes pod setup, exporter time, and bundle transfer.

This was CPU-only **simulation and data generation**. The GPU benchmark accelerated model feature extraction and training; Gazebo did not use a GPU. [Acquisition and hardware record](environment.json) · [Collector](../../../../../scripts/warehouse-energy/transfer_deck.py) · [Exporter](../../../../../scripts/warehouse-energy/build_deck_dataset.py)

## Reproduce the model benchmark

Stage and checksum the artifacts listed in [published-inputs.json](published-inputs.json) under their listed names. From the warehouse archive root, run `shasum -a 256 -c SHA256SUMS`. Copy the bundles from `large-benchmark/dataset/` into the same `data/` directory as `large_train.zip`, `large_validation.zip`, and `large_calibration.zip`. The prefix keeps the earlier training bundles intact. Run CPU and GPU sequentially from the repository root in the recorded PyTorch image with a fresh output directory for each invocation.

```sh
CUDA_VISIBLE_DEVICES="" python apps/mission-learning/benchmark_small.py cpu large data \
  docs/validation/warehouse-energy/mission-learning/large-benchmark/protocol.json results/cpu-large
python apps/mission-learning/benchmark_small.py cuda large data \
  docs/validation/warehouse-energy/mission-learning/large-benchmark/protocol.json results/a10g-large
```

Each command performs a warm-up, three timed fits, and held-out scoring. The records retain input and source hashes, per-run times, fit selection details, and held-out metrics. To reproduce data collection, start eight workers from the pinned simulator image and assign shard indices 0–7 with `transfer_deck.py collect adapt --protocol protocol.json --workers 8 --shard N --jobs 3 --rtf 6 --output RAW`; retain each raw shard before running the independent exporter.

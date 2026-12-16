# Small warehouse benchmark on OpenShift

On 7 December 2026, two CPU-only workers generated **64 audited transfer-deck traversals in 333.8 seconds**. On identical training bundles, one NVIDIA A10G fitted the v1 model **4.26× faster** than two PyTorch CPU threads on the same host. Each median uses three timed repetitions after one excluded warm-up per device and workload. [Machine-readable results](summary.json) · [Hardware and image identities](environment.json)

## Training and fine-tuning

| Training workload | Examples | CPU seconds, median (range) | A10G seconds, median (range) | Speedup |
| --- | ---: | ---: | ---: | ---: |
| V1 baseline | 156 | 8.59 (8.08–8.74) | 2.02 (2.02–2.15) | 4.26× |
| Deck, ordinary Gazebo appearance | 224 | 8.03 (7.85–8.10) | 4.65 (4.59–4.76) | 1.73× |
| Deck, offline brightness variation | 224 | 7.97 (7.69–8.07) | 4.60 (4.54–4.63) | 1.73× |
| Deck, varied Gazebo light and floor | 224 | 8.06 (7.87–8.10) | 4.65 (4.61–4.69) | 1.73× |

Each timed repetition reads local input bundles and starting weights, preprocesses the observations, builds the frozen ResNet-18 feature cache from scratch, fits and selects the predictors, and writes the fitted checkpoint. V1 also writes its normal validation reports. Each deck row times the combined camera-and-telemetry predictor. Calibration, scoring on the held-out sets, pipeline scheduling, image pulling, and transferring inputs are outside the training timer. The historical 24-second v1 Fit stage and 49-second v3 three-variant pipeline have broader timing boundaries. [V1 pipeline receipt](../v1/run.json) · [V3 pipeline receipt](../v3/run.json)

Both arms ran sequentially on the same AMD EPYC 7R32 OpenShift node, in the same digest-pinned container, with a four-vCPU limit and two PyTorch compute threads. The CPU process hid CUDA and asserted that CUDA was unavailable. The GPU process used one NVIDIA A10G, FP32, and disabled TF32. Batch sizes, seeded initialization or parent weights, training steps, checkpoint selection, and data ordering were matched. CUDA events measured encoding and synchronization bounded the timed phases. The cold training image pull took 236.7 seconds and downloading and verifying the ten published input artifacts from MinIO took 0.56 seconds. A one-off job on a cold node can spend more time starting than fitting this workload. [Environment](environment.json) · [Benchmark driver](../../../../../apps/mission-learning/benchmark_small.py) · [Published inputs](published-inputs.json)

### Stage timings in seconds

| Workload and device | CPU input preprocessing | Encoder | Whole feature phase | Predictor fitting |
| --- | ---: | ---: | ---: | ---: |
| V1 baseline, CPU | 1.08 | 6.09 | 7.32 | 0.28 |
| V1 baseline, A10G | 1.08 | 0.11 | 1.23 | 0.35 |
| Deck, ordinary Gazebo appearance, CPU | 1.35 | 4.29 | 5.82 | 1.95 |
| Deck, ordinary Gazebo appearance, A10G | 1.36 | 0.09 | 1.51 | 2.78 |
| Deck, offline brightness variation, CPU | 1.35 | 4.25 | 5.76 | 1.90 |
| Deck, offline brightness variation, A10G | 1.33 | 0.09 | 1.50 | 2.73 |
| Deck, varied Gazebo light and floor, CPU | 1.35 | 4.31 | 5.81 | 1.97 |
| Deck, varied Gazebo light and floor, A10G | 1.36 | 0.09 | 1.52 | 2.78 |

The whole feature phase includes ZIP reads, CPU image preprocessing, host-to-device transfer where applicable, and encoding. The preprocessing and encoder columns are nested within that phase. Encoding measures the frozen feature computation with CPU wall time or CUDA device events. The end-to-end speedup column above uses median training wall times. Per-run values, the excluded warm-ups, and the selected epochs are in the timing records. [V1 CPU](cpu-v1.json) · [V1 GPU](cuda-v1.json) · [Ordinary CPU](cpu-nominal.json) · [Ordinary GPU](cuda-nominal.json) · [Brightness CPU](cpu-augmented.json) · [Brightness GPU](cuda-augmented.json) · [Varied scene CPU](cpu-varied.json) · [Varied scene GPU](cuda-varied.json)

## CPU simulation and data preparation

Each of the two Intel Xeon Platinum 8375C pods ran up to two Gazebo processes with a four-vCPU limit and a target real-time factor of six. Both OGRE2 logs identified Mesa llvmpipe (LLVM 20.1.2, 256 bits) as the actual renderer. The eight layout seeds covered four left-side decks and four right-side decks. Each layout was driven left and right, empty and with 0.5 kg, under ordinary conditions and again with seeded ambient light and floor brightness. The order of the two conditions was reversed on the second worker. Maps, payloads, cart schedules, and speed rules matched across the two appearances. [Ordinary protocol](nominal.json) · [Varied protocol](varied.json) · [Source digests](sources.json)

| Collection metric | Measured |
| --- | ---: |
| Accepted traversals / attempts | 64 / 64 |
| First attempt through last accepted traversal | 333.75 s |
| Accepted traversals per elapsed hour, at this concurrency | 690.3 |
| Sum of individual traversal wall times | 0.343 worker-hours |
| Independent local re-audit and export of the two 32-example bundles | 3.65 s |
| First attempt through both audited bundles ready locally, including transfer | approximately 344 s |
| Raw attempt files / compressed shard archives | 199.5 MiB / 36.6 MiB |

The acquisition interval starts after simulator setup. The independent exporter checked raw hashes, matched conditions, RGB-D timing, both driven paths, and measured costs. The cross-host bundle-ready estimate accounts for the observed workstation/worker clock offset. The archived receipts give each attempt's duration and raw digest. [Acquisition measurements](acquisition.json) · [Clock measurements](clock-samples.json) · [Private object-store paths and verified digests](benchmark-archives.json)

## Training inputs and held-out checks

V1 used the published 60 dispatch and 96 bay training examples, plus the original validation split. Every deck model started from the same registered v1 checkpoint and trained for 240 epochs on 96 older bay examples, 96 original deck examples, and 32 pilot examples. The brightness arm used the ordinary pilot bundle with one fixed brightness factor per layout, sampled uniformly from 0.8–1.2 using Python's random seed `brightness-20261207-<group>`. The transform was applied offline to the recorded RGB files. All 96 derived RGB frames passed the cue-side check. All 96 depth files, labels, and example records matched the originals byte-for-byte. [Dataset provenance](benchmark-archives.json) · [Original fit implementation](../../../../../apps/mission-learning/deck_model.py)

The final checkpoint from each device was scored outside the training timer. On the original v1 calibration split, CPU and GPU both made 42/44 correct decisive dispatch choices and 48/48 correct decisive bay choices. The deck rows below use 24 published later layouts and 12 original-style layouts. They measure accuracy on those distributions. Generalization to unseen lighting conditions requires a separate shifted test set. [V1 CPU results](cpu-v1.json) · [V1 GPU results](cuda-v1.json) · [Held-out dataset](../v3/evaluation/dataset.json)

| Fine-tune | Faster deck choices, CPU / A10G | Faster legacy choices, CPU / A10G | Deck time MAE in seconds, CPU / A10G |
| --- | ---: | ---: | ---: |
| Deck, ordinary Gazebo appearance | 48/48 · 48/48 | 24/24 · 24/24 | 3.601 · 3.429 |
| Deck, offline brightness variation | 48/48 · 48/48 | 24/24 · 24/24 | 3.128 · 3.154 |
| Deck, varied Gazebo light and floor | 48/48 · 48/48 | 24/24 · 24/24 | 3.001 · 3.014 |

## Reproduce the timing

Stage the artifacts from the two manifests under their listed filenames in a local `data/` directory, verify the SHA-256 values, and use the recorded PyTorch image and device settings. On the CPU run, set `CUDA_VISIBLE_DEVICES` to an empty value before starting Python. On the GPU run, expose one A10G. From the repository root, run the benchmark for `v1`, `nominal`, `augmented`, or `varied` with a fresh output directory each time. Each invocation performs the warm-up, three timed fits, and held-out check. [Published artifacts](published-inputs.json) · [New pilot artifacts](benchmark-archives.json) · [Runtime and allocation](environment.json)

```sh
CUDA_VISIBLE_DEVICES="" python apps/mission-learning/benchmark_small.py cpu v1 data \
  config/warehouse-energy/mission-transfer-deck-v3.json results-cpu-v1
python apps/mission-learning/benchmark_small.py cuda v1 data \
  config/warehouse-energy/mission-transfer-deck-v3.json results-a10g-v1
```

For collection, run `transfer_deck.py collect adapt --protocol FILE --workers 2 --shard I --jobs 2 --rtf 6 --output DIR` for both protocol files and both shard indices in the pinned simulator image. Use the CPU software-rendering environment from the hardware record. Export each condition using `build_deck_dataset.py adapt RAW EARLY_TRAIN OUTPUT --protocol FILE`, with the published v1 training pairs as the clear reference. The two retained raw shard archives each contain one shard for each appearance condition. [Collector](../../../../../scripts/warehouse-energy/transfer_deck.py) · [Exporter](../../../../../scripts/warehouse-energy/build_deck_dataset.py)

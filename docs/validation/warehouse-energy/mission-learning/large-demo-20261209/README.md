# Large-data transfer-deck demo rerun

Simulation-only replay comparing the original v1 model with v3 fine-tuned on the large synthetic dataset.

## Artifacts

- [Interactive replay](replay.html)
- [Delivery outcomes](deliveries.json)
- [Held-out scorecard](scorecard.json)
- [Training run and registered release](training-run.json), [fit report](fit.json), [registry readback](registry-readback.json)
- [Held-out evaluation run](heldout-run.json) and [evaluation details](heldout-evaluation.json)

## Training and held-out results

The OpenShift AI training run was `4c019ea5-7538-4b49-8b82-d48c0d355b70`. It used the large transfer-deck split: 2,000 training layouts (8,000 generated rows), plus 192 early/reference rows used by the fine-tune (8,192 fit rows total); validation and calibration each used 250 layouts (1,000 rows). The combined v3 checkpoint SHA-256 is `f06b9ff1f114427a41fb32291a5f4eec11622312f3426747c7996f789dac2cbc`.

On the separate held-out set, the large-data v3 model reduced mean later-block bay time from 76.42 s to 58.79 s over 48 paired trips / 24 layouts, a 17.63 s gain (95% interval: 15.66–19.81 s). On 24 legacy pairs / 12 layouts, it matched v1 at 46.14 s mean, with no measured regression. All paired gates passed.

## Live simulation deliveries

The four Gazebo/RMF/Nav2 deliveries use the same deterministic transfer-deck layout, one empty and one 0.5 kg payload for each model. All eight decisions (dispatch and bay choice for each delivery) returned verified served advice.

| Payload | Model | Bay time | Delivery time | Modeled energy |
| --- | --- | ---: | ---: | ---: |
| 0 kg | v1 | 69.116 s | 199.634 s | 0.557 Wh |
| 0 kg | large-data v3 | 48.434 s | 178.406 s | 0.498 Wh |
| 0.5 kg | v1 | 103.804 s | 232.730 s | 0.648 Wh |
| 0.5 kg | large-data v3 | 69.022 s | 198.764 s | 0.554 Wh |

The energy figures are the simulator's modeled estimates, not measurements from a physical robot. These are demonstration runs on one fixed layout; the held-out scorecard provides the broader paired evaluation. The shared v3 endpoint was restored to its prior registered checkpoint (`03ee97eea27f9bd3b00af806e758e17b5fa70b3fbc1ddd247ee71c655bd6e621`) after the runs.

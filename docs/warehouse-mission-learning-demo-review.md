# Can a robot learn which path to take from earlier missions?

**Proposed demo for review.** Use the transfer-deck demo to show how OpenShift AI can fine-tune a robot’s local navigation model from recorded camera frames, payload telemetry and crossing times. In Gazebo, fine-tuning cut mean bay crossing time from **76.4 to 58.8 seconds** across 24 new layouts. The paired saving was **17.6 seconds per crossing** (95% interval 15.7–19.8). [Paired scorecard](validation/warehouse-energy/mission-learning/v3/evaluation/scorecard.json)

## Watch the robot make the decision

Open the replay in a browser. It shows four completed simulated deliveries on the first test layout, with the blue transfer deck to the left of the pallet and the shared lane to the right. [Interactive replay](validation/warehouse-energy/mission-learning/v3/replay.html)

1. Select **Empty** and press **Play**. The original model (v1) sends the robot right and it crosses in **68.5 s**. The fine-tuned model (v3) sends it left across the deck and it crosses in **48.2 s**.
2. Select **0.5 kg**. The deck is in the same place. V3 now predicts **52.1 s** of extra travel time on the deck and **24.0 s** in the shared lane, relative to a clear passage. Both versions take the shared lane and cross in about **69 s**. This example shows both a choice that fine-tuning improved and one v1 already made correctly. [Recorded predictions, driven paths and times](validation/warehouse-energy/mission-learning/v3/deliveries.json)

## What the robot learned

In the original warehouse, an orange marker identified the slow side, and v1 already chose correctly on every marked test approach. The new bay introduces a decision that depends on two observations. **The camera tells the robot where the deck is. Payload telemetry tells it whether it is carrying a load.** The simulator enforces a depot rule that makes the deck faster when empty and the shared lane faster when loaded. The training target comes from driving both paths and measuring how long each took. At decision time, the model sees only observations available before the fork. [Original experiment](validation/warehouse-energy/mission-learning/v2/README.md) · [Training examples and measurements](validation/warehouse-energy/mission-learning/v3/README.md#what-the-model-learned-from-earlier-trips)

An OpenShift AI pipeline started with the registered v1 weights and updated the two layers that predict extra crossing time for each path. It used 96 new training traversals mixed with 96 earlier bay examples. Separate layouts served for model selection and calibration. OpenShift AI registered v3 before the test missions began and served both versions so the robot could act on their predictions. [Training run](validation/warehouse-energy/mission-learning/v3/run.json) · [Registry record](validation/warehouse-energy/mission-learning/v3/registry-readback.json) · [Served-model checks](validation/warehouse-energy/mission-learning/v3/shadow.json)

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

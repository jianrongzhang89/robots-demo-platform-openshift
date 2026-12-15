# Warehouse Zenoh federation on OpenShift

On 14 December 2026, four transfer-deck deliveries passed the [replay audit](../../../../../scripts/warehouse-energy/build_deck_replay.py) with `--federated`. Each used its own Gazebo, RMF, Nav2 and Zenoh router pods in `warehouse-energy`. Both predictions on each trip came from the [shared v1 and v3 endpoints](../v3/identities.json). The v3 checkpoint was `v3-03ee97eea27f`. The December 10 recording used a different v3 checkpoint.

[Open the offline replay](replay.html) · [Delivery and clock evidence](deliveries.json) · [Run the demo](../../../../../scripts/warehouse-energy/README.md#federated-warehouse-deliveries)

| Run | Payload | Model | Path | Bay time | Final clock in all three domains | Max RMF lag | Max Nav2 lag |
| --- | --- | --- | --- | ---: | ---: | ---: | ---: |
| `mission-9528d0ab2e` | Empty | v1 | Shared lane | 69.334 s | 216.462 s | 316 ms | 302 ms |
| `mission-b24ffdd2fb` | Empty | v3 | Deck | 48.774 s | 196.824 s | 340 ms | 296 ms |
| `mission-53f60a1ac9` | 0.5 kg | v1 | Shared lane | 69.000 s | 216.734 s | 302 ms | 276 ms |
| `mission-ff21b0bb94` | 0.5 kg | v3 | Shared lane | 69.002 s | 217.088 s | 274 ms | 340 ms |

Times use Gazebo simulation time. Lag measures the age of the latest remote status seen by the runner and includes the reporting interval. The requested real-time factor was 4. Relay drop counts include repeated startup and stationary timestamps. For each trip, the last timestamps matched the final Gazebo pose to the nanosecond. RMF completed the selected waypoint sequence, the driven side agreed with the Nav2 path and the costmap returned to its original geometry after advisory expiry.

During the empty v3 run, ROS graph inspection showed one local `/clock` publisher per domain. Nav2 and RMF each had three clock subscriptions. An earlier startup test timed out waiting for a costmap before Gazebo started. The launcher now checks TF and action availability first and requires the costmap before dispatch. The last two runs also probed both command routes before simulation startup.

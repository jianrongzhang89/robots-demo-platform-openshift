# Transfer-deck deliveries · 10 December 2026

[Open the saved replay](replay.html) · [Delivery results](deliveries.json) · [Archive index](live-archives.json) · [Build the offline replay](#build-the-offline-replay) · [Repeat the live deliveries](#reproduce)

These four live Gazebo deliveries used the latest registered v1 and v3 checkpoints for `warehouse-mission-cost`: `v1-6a31e8c79a00` (registry version ID 2) and `v3-f06b9ff1f114` (ID 9). The held-out scorecard comes from the 9 December evaluation of this same pair (OpenShift AI run `d2377449-d1da-40b5-992f-d360cca22965`).

| Payload | Checkpoint | Driven side | Bay time | Full delivery | Modeled energy |
| --- | --- | --- | ---: | ---: | ---: |
| Empty | v1 | Right / shared lane | 68.914 s | 199.078 s | 0.555 Wh |
| Empty | v3 | Left / deck | 48.402 s | 178.568 s | 0.499 Wh |
| 0.5 kg | v1 | Right / shared lane | 69.184 s | 199.484 s | 0.556 Wh |
| 0.5 kg | v3 | Right / shared lane | 69.036 s | 199.488 s | 0.556 Wh |

All four passed the replay audit: both decisions on each trip used timely, identity-verified responses, RMF reported arrival, and Nav2's planned side matched the measured trajectory. V3 used a temporary private endpoint so the shared v3 service could keep serving its earlier checkpoint. The temporary service and simulation workers were removed after archiving the recordings.

## Build the offline replay

The recordings and scorecard are in the project's private MinIO bucket. From the repository root, use Bash with an AWS CLI profile for that bucket, `jq`, `shasum`, and a Python environment with NumPy, Pillow and PyYAML. Set `MINIO_ENDPOINT` to your authenticated store's endpoint (e.g. a local port-forward to `svc/minio-mission:9000`). Downloads and generated files stay in a temporary directory.

```bash
set -e
run=$(mktemp -d)
mkdir "$run/live" "$run/replay"
base=s3://warehouse-missions/mission-learning/transfer-deck
fetch() {
  aws --endpoint-url "${MINIO_ENDPOINT:?set the MinIO endpoint}" s3 cp "$base/$1/$2/$3" "$run/$3"
  (cd "$run" && echo "$2  $3" | shasum -a 256 -c -)
}
while read -r name digest; do
  fetch raw/live "$digest" "$name.tar.gz"
  tar -xzf "$run/$name.tar.gz" -C "$run/live"
done <<'ARCHIVES'
p0-v1 db697636efe273ecae5f01d0a01d4eced7a72ac9c9eb4b4954a54d1e8973c495
p0-v3 1c7e2c13c360c2ce5d41bdbdb6ecd756b215a2372f063a56f37b0e6df1f3fad9
p1-v1 6cfac9c46682f30a2d0dd5395deaae7fabb0c7b05a9e6c62a3b2814cde50b048
p1-v3 be13a00905312188ed4a5708f1787977c67c0285b80804064db84f875e5136f2
ARCHIVES
fetch artifacts a41ca9425c9aca305c45935e224d8abb0fe57b221860653891843a829d826585 scorecard.json
jq -s '{v1: .[0].bay.identity, v3: .[1].bay.identity}' \
  "$run/live/p0-v1/decisions.json" "$run/live/p0-v3/decisions.json" > "$run/identities.json"
python3 scripts/warehouse-energy/build_deck_replay.py "$run/live" \
  "$run/identities.json" "$run/scorecard.json" "$run/replay"
```

Open `$run/replay/replay.html` in a browser. The companion `deliveries.json` lists the four results, including both predictions at each fork.

## Reproduce

Start with the `warehouse-energy` project, its ready v1 endpoint and a private v3 endpoint serving registry version 9. For this run the v3 service was named `warehouse-mission-v3-f06b9ff1f114`. Prepare a fresh worker using the [worker manifest](../../../../../config/warehouse-energy/mission-motion-worker.yaml) and [Pod setup instructions](../v1-motion/README.md#reproduce). Download `simulator.tar.gz` from the [source archive index](../v3/raw-archives.json) and verify its SHA-256. Using the identities from the archive step above, run from the repository root:

```sh
worker=mission-motion-worker
oc -n warehouse-energy wait --for=condition=Ready isvc/warehouse-mission-v3-f06b9ff1f114 --timeout=10m
oc -n warehouse-energy exec -i "$worker" -- tar -xzf - -C /work < simulator.tar.gz
oc -n warehouse-energy cp scripts/warehouse-energy/transfer_deck.py "$worker:/work/scripts/warehouse-energy/transfer_deck.py"
oc -n warehouse-energy cp "$run/identities.json" "$worker:/work/identities.json"
```

In Bash on the worker, drive the two payloads with each model. Use fresh directories: the driver will not overwrite a recording. `--checkpoint-service` selects the digest-named v3 service; the normal v1 endpoint serves the pinned baseline.

```bash
set -e
cd /work
source /opt/ros/jazzy/setup.bash
source /opt/rmf_demos_ws/install/setup.bash
mkdir live
PYTHONPATH="scripts/warehouse-energy:$PYTHONPATH" python3 -c \
  'from pathlib import Path; from run_mission_learning import compile_cart; compile_cart(Path("/work/live"))'
for version in v1 v3; do
  flags=()
  if [[ $version == v3 ]]; then flags=(--checkpoint-service); fi
  python3 scripts/warehouse-energy/transfer_deck.py drive "$version" 0 identities.json \
    "${flags[@]}" --rtf 4 --output "/work/live/p0-$version"
  python3 scripts/warehouse-energy/transfer_deck.py drive "$version" 0.5 identities.json \
    "${flags[@]}" --rtf 4 --output "/work/live/p1-$version"
done
```

Back on the workstation, select a new output directory so you can compare your replay with the archived one:

```sh
fresh=$(mktemp -d)
mkdir "$fresh/replay"
oc -n warehouse-energy cp "$worker:/work/live" "$fresh/live"
python3 scripts/warehouse-energy/build_deck_replay.py "$fresh/live" \
  "$run/identities.json" "$run/scorecard.json" "$fresh/replay"
```

After preserving the worker output, remove the worker and any temporary serving resources you created for this run.

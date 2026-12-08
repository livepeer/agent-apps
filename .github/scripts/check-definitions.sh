#!/usr/bin/env bash
set -euo pipefail

context=$1
image=$2
output=$3
work=$(mktemp -d "$RUNNER_TEMP/definitions.XXXXXX")
trap 'rm -rf "$work"' EXIT

jq -n --arg image "$image" '{apps: $image}' > "$work/images.json"
python3 runtime-app/generate.py --context "$context" --images "$work/images.json" \
  --output "$output" --all
python3 runtime-app/generate.py --context "$context" --images "$work/images.json" \
  --output "$work/smoke"
mv "$work/smoke/fal.toml" "$output/fal-smoke.toml"
mv "$work/smoke/tools.toml" "$output/tools-smoke.toml"

go -C "$PWD/.control-center" run -mod=readonly "$PWD/.github/scripts/validate-definitions.go" \
  "$image" "$output"/*.toml > "$output/compatibility.tsv"
cat "$output/compatibility.tsv"

#!/usr/bin/env bash
set -euo pipefail

context=$1
image=$2
output=$3
work=$(mktemp -d "$RUNNER_TEMP/definitions.XXXXXX")
trap 'rm -rf "$work"' EXIT

jq -n --arg image "$image" '{apps: $image}' > "$work/images.json"
python3 runtime-app/generate.py --context "$context" --images "$work/images.json" \
  --output "$output"

go -C "$PWD/.control-center" run -mod=readonly "$PWD/.github/scripts/validate-definitions.go" \
  "$image" "$output/fal.toml" "$output/fal-sized.toml" "$output/tools.toml" > "$output/compatibility.tsv"
cat "$output/compatibility.tsv"

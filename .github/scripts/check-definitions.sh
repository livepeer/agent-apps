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
python_image=$(awk '$1 == "FROM" {print $2; exit}' runtime-app/Dockerfile)
docker run --rm \
  --mount "type=bind,src=$(cd "$output" && pwd -P),dst=/definitions,readonly" \
  "$python_image" sh -ec '
    python3 -m pip install --disable-pip-version-check --no-cache-dir --only-binary=:all: openapi-spec-validator==0.9.0
    python3 -m openapi_spec_validator --schema 3.1 /definitions/*.openapi.json
  '

go -C "$PWD/.control-center" run -mod=readonly "$PWD/.github/scripts/validate-definitions.go" \
  "$image" "$output/fal.toml" "$output/tools.toml" "$output/daydream.toml"

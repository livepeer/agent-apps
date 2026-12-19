#!/usr/bin/env bash
set -euo pipefail

kind=$1
image=$2

if [[ $kind == tool-adapter || $kind == ffmpeg ]]; then
  if [[ $kind == tool-adapter ]]; then
    port=9090
    container=$(docker run --network=none -d \
      -e ORCH_URL=http://127.0.0.1:1 -e ORCH_SECRET=smoke \
      -e ADAPTER_URL=http://127.0.0.1:9090 \
      -e CAPABILITIES_JSON="$(cat tool-app/capabilities.example.json)" "$image")
  else
    port=8000
    container=$(docker run --network=none -d "$image")
  fi
  trap 'docker rm -f "$container" >/dev/null' EXIT
  ready=false
  for attempt in {1..20}; do
    if docker exec "$container" python -c \
      'import sys, urllib.request; urllib.request.urlopen("http://127.0.0.1:" + sys.argv[1] + "/health", timeout=1).read()' \
      "$port" >/dev/null 2>&1; then
      ready=true
      break
    fi
    sleep 1
  done
  if [[ $ready != true ]]; then
    docker logs "$container"
    exit 1
  fi
fi

case $kind in
  fal)
    docker run --rm --network=none "$image" --help
    exit
    ;;
  tool-adapter)
    exit
    ;;
  ffmpeg)
    docker exec "$container" ffmpeg -version
    docker exec "$container" ffprobe -version
    ;;
  runtime)
    checks=$(mktemp -d "$RUNNER_TEMP/managed-tests.XXXXXX")
    cp runtime-app/test_*.py runtime-app/{generate,openapi_spec}.py "$checks"
    chmod -R a+rX "$checks"
    docker run --rm --network=none -e PYTHONPATH=/app --entrypoint python \
      -v "$checks:/checks:ro" "$image" -m unittest discover -s /checks -p 'test_*.py'
    ;;
  *)
    echo "Unknown image kind: $kind" >&2
    exit 2
    ;;
esac

deps=$(mktemp -d "$RUNNER_TEMP/media-test-deps.XXXXXX")
python3 -m pip install --only-binary=:all: --target "$deps" pytest Pillow httpx
chmod -R a+rX "$deps"
if [[ $kind == runtime ]]; then
  suites=(/checks/tests/test_burn_real_render.py /checks/tests/test_output_contracts.py /checks/tests/test_regional.py)
  media_limits=(--cpus=2 --memory=4096m --tmpfs /tmp:rw,size=640m,mode=1777
    -e LIVEPEER_TOOL_SCRATCH_SLOTS=2 -e REGIONAL_BACKEND_TIMEOUT=480 -e VERIFY_MANAGED_REGIONAL_LOAD=1)
else
  suites=(/checks/tests)
  media_limits=()
fi
docker run --rm --network=none "${media_limits[@]}" --entrypoint python \
  -e PYTHONPATH=/test-deps -e REQUIRE_REAL_TOOLS=1 \
  -v "$deps:/test-deps:ro" -v "$PWD/tool-ffmpeg:/checks:ro" \
  "$image" -m pytest "${suites[@]}" -q -rP --durations=1 -p no:cacheprovider

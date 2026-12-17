#!/bin/bash
# Run on an idle host. No agent, credentials, network or trial directories.
set -euo pipefail
cd "$(dirname "$0")/.."
image=${IMAGE:-rjbench-public:v1.0}
id=$(docker image inspect "$image" --format '{{.Id}}')
active=$(docker ps --filter "ancestor=$id" -q)
if [[ -n "$active" ]]; then
  echo "An RJBench container is active. Wait for it to finish before calibration." >&2
  exit 1
fi
exec docker run --rm --network none --cpuset-cpus "${CPUSET:-0-2}" \
  -e DIAG_IMAGE="$id" -e OPENBLAS_NUM_THREADS=1 -e OMP_NUM_THREADS=1 \
  -v "$PWD/runner/diagnostic.py:/diagnostic.py:ro" \
  "$id" python /diagnostic.py hardware

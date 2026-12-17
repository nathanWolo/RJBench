#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
base=rjbench-public:base
image=${IMAGE:-rjbench-public:v1.0}
args=()
if [[ -n ${TF2_ARCHIVE_DIR:-} ]]; then
  args=(--build-arg TF2_SOURCE=archive --build-context "tf2=$TF2_ARCHIVE_DIR")
fi
docker build "${args[@]}" -t "$base" .
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
for task in tasks/jump_*_full.json; do
  read -r file digest < <(python3 -I -c 'import json,sys,os
t=json.load(open(sys.argv[1]))
print(os.path.basename(t["bsp"]),t["map_sha256"].lower())' "$task")
  [[ $file != jump_beef.bsp ]] || continue
  if [[ -f ${MAPS_DIR:-/dev/null}/$file ]]; then
    cp "$MAPS_DIR/$file" "$stage/$file"
  else
    curl -fsSL --retry 2 "https://cdn.jumpacademy.tf/?map=${file%.bsp}" -o "$stage/$file"
  fi
  echo "$digest  $stage/$file" | sha256sum --check
done
docker build -f docker/suite.Dockerfile --build-arg BASE="$base" --build-context "maps=$stage" -t "$image" .
docker run --rm --network none "$image" selftest
docker run --rm --network none "$image" bash -ec '
  python harness/suite.py build suites/completion.json /tmp/suite >/dev/null
  python - <<PY
import json
s = json.load(open("/tmp/suite/suite.json"))
assert s["scoring"] == "completion" and len(s["maps"]) == 6 and s["points_total"] == 158
print("Verified completion with 6 maps and 158 jumps")
PY'

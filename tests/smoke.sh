#!/usr/bin/env bash
# Offline stand-in, real runner and TF2. Use a new temporary directory on Linux.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
echo "Test artifacts: $tmp"
install -m 755 tests/mock_agent.sh "$tmp/fixture"
export RJB_AUTH=api RJB_OFFLINE=1 AGENT_BIN="$tmp/fixture" ANTHROPIC_API_KEY=offline-fixture RESUMES=0
run=(python3 rjbench run --agent claude --model fixture --time-limit 3m)
"${run[@]}" --out "$tmp/whole" --map jump_beef
python3 rjbench verify "$tmp/whole"
python3 rjbench render "$tmp/whole" --out "$tmp/sample.mp4"
test -s "$tmp/sample.mp4"
"${run[@]}" --out "$tmp/completion"
python3 rjbench verify "$tmp/completion"
python3 - "$tmp" <<'PY'
from pathlib import Path
import json,sys
for name in ('whole','completion'):
    m=json.loads((Path(sys.argv[1])/name/'manifest.json').read_text())
    assert m['verified'] and m['clock_ok'] and m['submissions']==1, m
    if name=='completion':
        assert m['points_total']==158
print('Smoke tests passed')
PY

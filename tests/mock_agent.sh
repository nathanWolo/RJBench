#!/usr/bin/env bash
# Stand-in for a CLI. No provider calls.
set -eu
if [[ $1 == --version ]]; then echo fixture; exit 0; fi
python - <<'PY'
from pathlib import Path
import sys
sys.path.insert(0,"/opt/rjbench/harness")
from tas import Toolkit
from rjb import make_tick

task = Path("task.json")
if not task.exists():
    task = Path("suite/jump_beef__j01_02.json")
Toolkit(task).submit([make_tick(forward=1, yaw=180) for _ in range(90)])
PY
echo '{"type":"result","subtype":"success","result":"fixture complete"}'

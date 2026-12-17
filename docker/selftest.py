"""Check that the server in this container runs and is deterministic.

    selftest                       a built-in run: fire one rocket, then walk forward
    selftest inputs.txt [task]     replay an input file twice on fresh servers

Exit code 0 means both fresh launches produced identical per-tick logs.
"""

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness"))

import rjb
import tas

IN_ATTACK, IN_FORWARD = 1, 8


def builtin_inputs():
    """Fire one rocket on the first tick, then walk forward for 6 seconds."""
    ticks = [rjb.make_tick(IN_ATTACK, 0.0, 0.0, -12.5, 200.3)]
    ticks += [rjb.make_tick(IN_FORWARD, 450.0, 0.0, 0.0, 180.0) for _ in range(400)]
    return ticks


def main():
    task_path = sys.argv[2] if len(sys.argv) > 2 else str(ROOT / "tasks" / "jump_beef_full.json")
    inputs = rjb.read_input_file(sys.argv[1]) if len(sys.argv) > 1 else builtin_inputs()
    task = rjb.load_task(task_path)
    toolkit = tas.Toolkit(task_path)

    logs, scores = [], []
    for k in range(2):
        out = f"selftest_{k}"
        started = time.time()
        result = rjb.evaluate(task, [inputs], mode="fresh", out=out, log=True)[0]
        path = rjb.RESULTS / out / f"{out}_f0000_t0000.log"
        states = rjb.read_states(path)
        logs.append(rjb.load_log(path))
        scores.append(toolkit.score(states, result["finished"]))
        print(f"launch {k}: {len(states) - 1} ticks in {time.time() - started:.1f} s, "
              f"end pos {states[-1]['pos']}", flush=True)

    same = logs[0] == logs[1]
    print(json.dumps({"deterministic": same, "score": scores[0]}, indent=1))
    sys.exit(0 if same else 1)


if __name__ == "__main__":
    main()

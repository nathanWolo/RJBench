"""Try three synthetic actions in real TF2 with no provider or credentials."""
import sys
sys.path.insert(0, "/opt/rjbench/harness")
from tas import Toolkit
from rjb import make_tick

tk = Toolkit("tasks/jump_beef_gap1.json")
def candidate(pitch):
    return [make_tick(7, forward=1, pitch=pitch, yaw=180)] + [
        make_tick(forward=1, yaw=180) for _ in range(99)]

pitches = [50, 65, 80]
for pitch, run in zip(pitches, tk.simulate_batch([candidate(p) for p in pitches])):
    print(pitch, "degrees, final position", run["states"][-1]["pos"])

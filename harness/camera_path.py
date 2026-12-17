"""Plan a watchable camera for a run, offline, for demos and videos.

A TAS turns its view sharply every tick to aim rockets and steer, which is hard to watch. This
replays a run once and plans a camera with the whole run known in advance:

- first-person: from the runner's eyes, looking along the smoothed direction of travel, and
  turning to the real aim before each rocket: on the tick a rocket is fired the camera looks
  exactly where the runner aimed it, so every shot leaves from the centre of the view.
- follow: a chase camera behind and above the runner, along the smoothed direction of travel,
  kept on the runner's side of walls.

From the RJBench folder:

    python harness/camera_path.py --task tasks/jump_beef_full.json --inputs run.txt \
        --mode first-person --out results/camera/run_fp.txt

The path file is read by plugin/rjb_camera.sp (a camera bot for SourceTV demos) and by
harness/video.py --camera-path. Its format:

    # rjb camera path v1 mode=<first-person|follow> ticks=<N>
    start <buttons> <forwardmove> <sidemove> <upmove> <pitch> <yaw>   (the run's first input)
    <x> <y> <z> <pitch> <yaw>                                         (one line per input)

Line i is the camera after input i is applied. In first-person mode x y z are the runner's eye
position, which the plugin takes from the runner itself.
"""

import argparse
import math
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mapgeo
import rjb

TELEPORT_JUMP = 300.0
MIN_SPEED = 150.0          # below this horizontal speed the view holds its direction
EYE_STAND, EYE_DUCK = mapgeo.EYE_HEIGHT, 45.0
LEAD, HOLD, TAIL = 14, 2, 16      # ticks to turn to a shot, hold it, and turn back
FOLLOW_BACK, FOLLOW_UP = 190.0, 70.0


def wrap(a):
    return (a + 180.0) % 360.0 - 180.0


def segments(states):
    """Index ranges with no teleport inside."""
    cuts = [0] + [i for i in range(1, len(states))
                  if math.dist(states[i]["pos"], states[i - 1]["pos"]) > TELEPORT_JUMP] + [len(states)]
    return [(a, b) for a, b in zip(cuts, cuts[1:]) if b > a]


def gaussian(values, sigma, lo, hi):
    """Zero-phase Gaussian smoothing of values[lo:hi] in place."""
    if sigma <= 0 or hi - lo < 2:
        return
    radius = int(3 * sigma)
    kernel = np.exp(-0.5 * (np.arange(-radius, radius + 1) / sigma) ** 2)
    seg = np.asarray(values[lo:hi], dtype=float)
    padded = np.pad(seg, radius, mode="edge")
    smooth = np.convolve(padded, kernel / kernel.sum(), mode="valid")
    values[lo:hi] = list(smooth)


def travel_view(states, sigma_yaw=12.0, sigma_pitch=12.0):
    """Smoothed yaw along the horizontal velocity and a gentle pitch, per state."""
    n = len(states)
    yaw = [None] * n
    pitch = [0.0] * n
    for i, s in enumerate(states):
        vx, vy, vz = s["vel"]
        speed = math.hypot(vx, vy)
        if speed > MIN_SPEED:
            yaw[i] = math.degrees(math.atan2(vy, vx))
        climb = math.degrees(math.atan2(vz, max(speed, 1.0)))
        pitch[i] = 8.0 + max(-20.0, min(25.0, -0.25 * climb))
    for lo, hi in segments(states):
        # Hold the last known direction through slow stretches, and fill the start from the first.
        first = next((yaw[i] for i in range(lo, hi) if yaw[i] is not None), states[lo]["yaw"])
        last = first
        for i in range(lo, hi):
            last = yaw[i] if yaw[i] is not None else last
            yaw[i] = last
        for i in range(lo + 1, hi):          # unwrap so smoothing never averages across +-180
            yaw[i] = yaw[i - 1] + wrap(yaw[i] - yaw[i - 1])
        gaussian(yaw, sigma_yaw, lo, hi)
        gaussian(pitch, sigma_pitch, lo, hi)
    return yaw, pitch


def fire_ticks(states):
    """Inputs on which a rocket left the launcher."""
    return [i for i in range(len(states) - 1)
            if states[i + 1]["clip"] < states[i]["clip"]
            or states[i + 1]["rockets_in_flight"] > states[i]["rockets_in_flight"]]


def bump(t, f):
    """Weight of the shot at input f, seen at input t: eases in, holds, eases out."""
    d = t - f
    if -HOLD <= d <= HOLD:
        return 1.0
    if -HOLD - LEAD < d < -HOLD:
        x = (d + HOLD + LEAD) / LEAD
    elif HOLD < d < HOLD + TAIL:
        x = 1.0 - (d - HOLD) / TAIL
    else:
        return 0.0
    return 0.5 - 0.5 * math.cos(math.pi * x)


def first_person(states, inputs):
    """Per input: (pitch, yaw) for the camera after that input."""
    n = len(inputs)
    after = states[1:n + 1]
    yaw, pitch = travel_view(after)
    # Every shot is shown at its exact aim on its firing tick. The turn's direction is fixed at
    # the firing tick (the shorter way round), so the view never flips sides mid-turn.
    targets = [(f, inputs[f][4], yaw[f] + wrap(inputs[f][5] - yaw[f])) for f in fire_ticks(states)]
    out_yaw, out_pitch = list(yaw), list(pitch)
    k = 0
    for t in range(n):
        while k < len(targets) and targets[k][0] + HOLD + TAIL <= t:
            k += 1
        best_w, best = 0.0, None
        for f, tp, ty in targets[k:k + 3]:
            w = bump(t, f)
            if w > best_w:
                best_w, best = w, (tp, ty)
        if best:
            out_yaw[t] = yaw[t] + (best[1] - yaw[t]) * best_w
            out_pitch[t] = pitch[t] + (best[0] - pitch[t]) * best_w
    for f, tp, ty in targets:              # exact on the firing tick, whatever the blending did
        out_pitch[f], out_yaw[f] = tp, ty
    return [(max(-89.0, min(89.0, p)), wrap(y)) for p, y in zip(out_pitch, out_yaw)], len(targets)


def eye(state):
    p = state["pos"]
    return [p[0], p[1], p[2] + (EYE_DUCK if state.get("ducked") else EYE_STAND)]


def follow(states, inputs, geo):
    """Per input: (x, y, z, pitch, yaw) of a chase camera after that input."""
    n = len(inputs)
    after = states[1:n + 1]
    yaw, _ = travel_view(after, sigma_yaw=20.0)
    wanted = []
    for s, y in zip(after, yaw):
        e = eye(s)
        r = math.radians(y)
        wanted.append([e[0] - FOLLOW_BACK * math.cos(r), e[1] - FOLLOW_BACK * math.sin(r), e[2] + FOLLOW_UP])
    xs, ys, zs = ([w[k] for w in wanted] for k in range(3))
    for lo, hi in segments(after):
        for series in (xs, ys, zs):
            gaussian(series, 6.0, lo, hi)
    # Stay on the runner's side of walls: pull the camera in where a wall is in the way, starting a
    # little early and easing, so it does not jump when the wall appears.
    focus = [np.array(s["pos"]) + np.array([0.0, 0.0, 40.0]) for s in after]
    reach = [geo.trace(list(focus[i]), [xs[i], ys[i], zs[i]])["fraction"] for i in range(len(after))]
    for lo, hi in segments(after):
        window = [min(reach[max(lo, i - 10):min(hi, i + 11)]) for i in range(lo, hi)]
        reach[lo:hi] = window
        gaussian(reach, 4.0, lo, hi)
    out = []
    for i, s in enumerate(after):
        cam = focus[i] + (np.array([xs[i], ys[i], zs[i]]) - focus[i]) * max(min(reach[i], 1.0) - 0.08, 0.05)
        look = focus[i] - cam
        dist = max(np.linalg.norm(look), 1e-6)
        out.append((float(cam[0]), float(cam[1]), float(cam[2]),
                    -math.degrees(math.asin(max(-1.0, min(1.0, look[2] / dist)))),
                    math.degrees(math.atan2(look[1], look[0]))))
    return out


def replay(task, inputs, name):
    out = f"camera_{name}"
    with rjb.server_lock(out):
        rjb.evaluate(task, [inputs], mode="fresh", out=out, log=True)
        return rjb.read_states(rjb.RESULTS / out / f"{out}_f0000_t0000.log")


def write_path(path, mode, inputs, rows):
    b, fwd, side, up, p, y = inputs[0]
    with open(path, "w", newline="\n") as f:
        f.write(f"# rjb camera path v1 mode={mode} ticks={len(rows)}\n")
        f.write(f"start {int(b)} {fwd:.1f} {side:.1f} {up:.1f} {p:.9g} {y:.9g}\n")
        for r in rows:
            f.write(" ".join(f"{v:.3f}" for v in r) + "\n")


def read_path(path):
    """(mode, rows) of a camera path file; rows are (x, y, z, pitch, yaw)."""
    mode, rows = None, []
    for line in open(path):
        if line.startswith("#"):
            mode = line.split("mode=")[1].split()[0]
        elif not line.startswith("start") and line.strip():
            rows.append(tuple(float(v) for v in line.split()))
    return mode, rows


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--task", required=True)
    parser.add_argument("--inputs", required=True)
    parser.add_argument("--mode", choices=["first-person", "follow"], default="first-person")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    task = rjb.load_task(args.task)
    inputs = rjb.read_input_file(args.inputs)
    states = replay(task, inputs, Path(args.out).stem)
    if args.mode == "first-person":
        view, shots = first_person(states, inputs)
        rows = [tuple(eye(s)) + v for s, v in zip(states[1:], view)]
        print(f"{len(rows)} ticks, {shots} shots shown")
    else:
        rows = follow(states, inputs, mapgeo.for_task(str(rjb.ROOT / task["bsp"]), task))
        print(f"{len(rows)} ticks")
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    write_path(args.out, args.mode, inputs, rows)
    print(args.out)


if __name__ == "__main__":
    main()

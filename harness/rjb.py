"""RJBench harness: make inputs, replay them on a TF2 server, time and compare runs.

Usage (from the RJBench folder):

    python harness/rjb.py inputs
    python harness/rjb.py run --input random --trials 5 --restarts 3 --timescale 20
    python harness/rjb.py compare results/random_ts1 results/random_ts20
    python harness/rjb.py timed --task tasks/jump_beef_gap1.json --mode fresh my-inputs.txt

`run` repeats one input file to test repeatability. `timed` plays one or more
input files on a task (a map, a start state and a finish volume) and reports
how many ticks each took to reach the finish. Timed runs have three modes:

    session  one server launch, runs back to back (fastest; map timers keep running)
    reload   one server launch, the map is reloaded before every run
    fresh    a new server launch for every run (the reference result)
"""

import argparse
import contextlib
import json
import math
import os
import random
import re
import shutil
import socket
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# The server install. RJB_SERVER points somewhere else, e.g. the copy baked into the
# Docker image when the repository itself is mounted from outside.
SERVER = Path(os.environ.get("RJB_SERVER") or ROOT / "server")
TF = SERVER / "tf"
DATA = TF / "addons" / "sourcemod" / "data" / "rjb"
INPUTS = ROOT / "harness" / "inputs"
RESULTS = Path(os.environ.get("RJB_RESULTS") or ROOT / "results")
SERVER_EXE = "srcds_win64.exe" if sys.platform == "win32" else "srcds_linux64"

TICK_RATE = 200.0 / 3.0  # TF2 servers run at 66.67 ticks per second
PRE_TICKS = 66           # must match PRE_TICKS in plugin/rjb_replay.sp
SETUP_TICKS = 400        # ticks a map load spends before the first run (bot join, round wait)

# Source engine button bits.
IN_ATTACK = 1 << 0
IN_JUMP = 1 << 1
IN_DUCK = 1 << 2
IN_FORWARD = 1 << 3
IN_BACK = 1 << 4
IN_MOVELEFT = 1 << 9
IN_MOVERIGHT = 1 << 10

MOVE_SPEED = 450.0

# Columns of a trial log line after the two leading integers (index, tick).
FIELDS = ["pos_x", "pos_y", "pos_z", "vel_x", "vel_y", "vel_z", "pitch", "yaw",
          "flags", "health", "clip", "rockets", "rocket_x", "rocket_y", "rocket_z",
          "max_speed", "round_state"]
FLOAT_FIELDS = {"pos_x", "pos_y", "pos_z", "vel_x", "vel_y", "vel_z", "pitch", "yaw",
                "rocket_x", "rocket_y", "rocket_z", "max_speed"}

TRIAL_RE = re.compile(
    r"^trial (\d+) input=(\S+) start_tick=(\d+) ticks=(\d+) real_ms=(\d+) round_ok=(\d) "
    r"finished=(\d) finish_ticks=(-?\d+) min_dist=(\S+) final=\S+ \S+ \S+ \((\S+) (\S+) (\S+)\)",
    re.M)


# ---------------------------------------------------------------------------
# Input files
# ---------------------------------------------------------------------------

def f32(value):
    """Round a Python float to the nearest 32-bit float."""
    return struct.unpack("<f", struct.pack("<f", value))[0]


def wrap_yaw(yaw):
    return (yaw + 180.0) % 360.0 - 180.0


def make_tick(buttons=0, forward=0, side=0, pitch=0.0, yaw=0.0):
    """One input line. forward/side are -1, 0 or 1; matching button bits are added."""
    if forward > 0:
        buttons |= IN_FORWARD
    elif forward < 0:
        buttons |= IN_BACK
    if side > 0:
        buttons |= IN_MOVERIGHT
    elif side < 0:
        buttons |= IN_MOVELEFT
    return (buttons, forward * MOVE_SPEED, side * MOVE_SPEED, 0.0,
            f32(max(-89.0, min(89.0, pitch))), f32(wrap_yaw(yaw)))


def scripted_inputs():
    """A hand-written sequence: run, rocket jump, air strafe, second rocket, hops."""
    ticks = []
    yaw = 0.0
    for _ in range(20):                       # stand still
        ticks.append(make_tick(yaw=yaw))
    for _ in range(58):                       # run forward
        ticks.append(make_tick(forward=1, yaw=yaw))
    for _ in range(2):                        # crouch, turn around, look down
        ticks.append(make_tick(IN_DUCK, forward=1, pitch=75.0, yaw=yaw + 180.0))
    yaw += 180.0
    ticks.append(make_tick(IN_DUCK | IN_JUMP | IN_ATTACK, forward=-1, pitch=75.0, yaw=yaw))
    pitch = 75.0
    for i in range(40):                       # air strafe left
        yaw += 1.2
        pitch = max(30.0, pitch - 1.5)
        buttons = IN_DUCK if i < 10 else 0
        ticks.append(make_tick(buttons, side=-1, pitch=pitch, yaw=yaw))
    for _ in range(80):                       # hold fire looking down: second rocket fires
        yaw += 1.2                            # on the first tick the weapon allows it
        ticks.append(make_tick(IN_ATTACK, side=-1, pitch=85.0, yaw=yaw))
    for i in range(200):                      # air strafe right, with two more shots
        yaw -= 0.8
        buttons = 0
        if i == 60 or 130 <= i < 145:
            buttons |= IN_ATTACK
        ticks.append(make_tick(buttons, side=1, pitch=60.0, yaw=yaw))
    for i in range(200):                      # run and hop
        buttons = IN_JUMP if i % 40 == 0 else 0
        ticks.append(make_tick(buttons, forward=1, pitch=10.0, yaw=yaw))
    return ticks


def random_inputs(seed=1234, length=1500):
    """Seeded random holds and turns, with plenty of rockets. Deliberately chaotic."""
    rng = random.Random(seed)
    ticks = []
    yaw = 0.0
    pitch = 0.0
    while len(ticks) < length:
        hold = rng.randint(5, 40)
        forward = rng.choice([-1, 0, 1, 1])
        side = rng.choice([-1, 0, 1])
        yaw_rate = rng.uniform(-4.0, 4.0)
        pitch_target = rng.choice([85.0, 70.0, 45.0, 10.0, -20.0])
        buttons = 0
        if rng.random() < 0.35:
            buttons |= IN_ATTACK
        if rng.random() < 0.25:
            buttons |= IN_DUCK
        jump_at = rng.randrange(hold) if rng.random() < 0.5 else -1
        for i in range(hold):
            yaw += yaw_rate
            pitch += (pitch_target - pitch) * 0.2
            extra = IN_JUMP if i == jump_at else 0
            ticks.append(make_tick(buttons | extra, forward, side, pitch, yaw))
    return ticks[:length]


def ledge_inputs(length=1500):
    """Keep walking forward (yaw 180) with weaving, hops and rockets.

    Meant to start on a jump map's ledge so the bot repeatedly falls into the
    fail teleport, returns to the respawn point and passes through regen zones.
    """
    ticks = []
    for i in range(length):
        yaw = 180.0 + 25.0 * math.sin(i / 37.0)
        side = (-1, 0, 1)[(i // 50) % 3]
        buttons = 0
        if 40 <= i % 120 < 60:
            buttons |= IN_ATTACK
        if i % 45 == 0:
            buttons |= IN_JUMP
        ticks.append(make_tick(buttons, forward=1, side=side, pitch=55.0, yaw=yaw))
    return ticks


def write_input_file(path, ticks):
    with open(path, "w", newline="\n") as f:
        f.write("# buttons forwardmove sidemove upmove pitch yaw\n")
        for buttons, forward, side, up, pitch, yaw in ticks:
            f.write(f"{int(buttons)} {forward:.1f} {side:.1f} {up:.1f} {pitch:.9g} {yaw:.9g}\n")


def read_input_file(path):
    ticks = []
    with open(path) as f:
        for line in f:
            parts = line.split()
            if not parts or parts[0].startswith("#"):
                continue
            ticks.append((int(float(parts[0])),) + tuple(float(x) for x in parts[1:6]))
    return ticks


def write_inputs(name, ticks):
    INPUTS.mkdir(parents=True, exist_ok=True)
    path = INPUTS / f"{name}.txt"
    write_input_file(path, ticks)
    return path


def cmd_inputs(args):
    for name, ticks in (("scripted", scripted_inputs()), ("random", random_inputs()),
                        ("ledge", ledge_inputs())):
        path = write_inputs(name, ticks)
        shots = sum(1 for t in ticks if t[0] & IN_ATTACK)
        print(f"{path.relative_to(ROOT)}: {len(ticks)} ticks, fire held on {shots}")


# ---------------------------------------------------------------------------
# Running the server
# ---------------------------------------------------------------------------

_lock_depth = {}


@contextlib.contextmanager
def server_lock(key):
    """Hold the lock named `key` for this process; other processes wait their turn.

    Jobs with different names run side by side, each on its own server. Two jobs with
    the same name would overwrite each other's files, so `evaluate` takes the lock
    named after its job, and a caller that reads a job's logs afterwards holds a lock
    of its own around both. The lock is an OS lock on a file, so it is released even
    if the holder crashes. It can be taken again inside itself by the same process
    (not by a second thread).
    """
    if _lock_depth.get(key):
        _lock_depth[key] += 1
        try:
            yield
        finally:
            _lock_depth[key] -= 1
        return
    locks = RESULTS / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    with open(locks / f"{key}.lock", "a+") as handle:
        handle.seek(0)
        if sys.platform == "win32":
            import msvcrt
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    time.sleep(0.2)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        _lock_depth[key] = 1
        try:
            yield
        finally:
            _lock_depth[key] = 0
            handle.seek(0)
            if sys.platform == "win32":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def job_path(name):
    return DATA / f"job_{name}.cfg"


def write_job(settings):
    """Write the job file for the job named settings["out"]."""
    lines = ['"job"', "{"]
    lines += [f'\t"{key}"\t"{value}"' for key, value in settings.items() if value is not None]
    lines.append("}")
    DATA.mkdir(parents=True, exist_ok=True)
    job_path(settings["out"]).write_text("\n".join(lines) + "\n")


def free_port():
    """A UDP and TCP port on 127.0.0.1 that nothing is using right now."""
    for _ in range(200):
        port = random.SystemRandom().randrange(27100, 28900)
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp, \
                    socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
                udp.bind(("127.0.0.1", port))
                tcp.bind(("127.0.0.1", port))
            return port
        except OSError:
            continue
    raise RuntimeError("no free port for a game server")


def launch_server(exe, game_map, timeout, name):
    """Run a server on the job named `name` until the plugin quits it.

    Each launch has its own job file, port and console log, so launches for
    different jobs can run at the same time. Returns (seconds, timed_out).
    """
    console = TF / f"console_{name}.log"
    if console.exists():
        console.unlink()
    cmd = [str(SERVER / exe), "-console", "-game", "tf", "-nomaster", "-nohltv",
           "-ip", "127.0.0.1", "-port", str(free_port()),
           "-rjbjob", job_path(name).name, "+con_logfile", console.name,
           "+sv_lan", "1", "+maxplayers", "4",
           "+tf_allow_server_hibernation", "0", "+sv_cheats", "1",
           "+map", game_map]
    started = time.time()
    if sys.platform == "win32":
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = 7  # minimized, not activated
        proc = subprocess.Popen(cmd, cwd=str(SERVER), startupinfo=info,
                                creationflags=subprocess.CREATE_NEW_CONSOLE)
    else:
        # What Valve's srcds_run_64 script sets up; the output is in the console log.
        env = dict(os.environ)
        env["LD_LIBRARY_PATH"] = f"{SERVER}:{SERVER / 'bin' / 'linux64'}:" + env.get("LD_LIBRARY_PATH", "")
        proc = subprocess.Popen(cmd, cwd=str(SERVER), env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        proc.wait(timeout=timeout)
        return time.time() - started, False
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        return time.time() - started, True


def collect_outputs(name, result_dir):
    """Copy a job's summary, logs and console output into the results folder."""
    produced = sorted((DATA / "out").glob(f"{name}_*"))
    for path in produced:
        shutil.copy2(path, result_dir / path.name)
    console = TF / f"console_{name}.log"
    if console.exists():
        shutil.copy2(console, result_dir / f"{name}_console.log")
        console.unlink()
    return produced


def parse_summary(path):
    """Return (done, error, runs) from a job summary file."""
    if not path.exists():
        return False, "no summary file", []
    text = path.read_text()
    runs = []
    for m in TRIAL_RE.finditer(text):
        finished = m[7] == "1"
        runs.append({
            "run": int(m[1]),
            "input": m[2],
            "start_tick": int(m[3]),
            "ticks_played": int(m[4]),
            "real_ms": int(m[5]),
            "round_ok": m[6] == "1",
            "finished": finished,
            "ticks": int(m[8]) if finished else None,
            "min_dist": float(m[9]),
            "final": (float(m[10]), float(m[11]), float(m[12])),
        })
    error = re.search(r"^error (.*)$", text, re.M)
    done = re.search(r"^done$", text, re.M) is not None
    return done, error[1] if error else None, runs


def fresh_dir(path):
    if path.exists():
        shutil.rmtree(path)
    path.mkdir(parents=True)
    return path


def clear_outputs(name):
    out_dir = DATA / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob(f"{name}_*"):
        old.unlink()


# ---------------------------------------------------------------------------
# Repeatability runs
# ---------------------------------------------------------------------------

def read_start(summary_path):
    """Start position and angles recorded by a finished job, as job.cfg strings."""
    text = summary_path.read_text()
    m = re.search(r"^start pos=\S+ \S+ \S+ \((\S+) (\S+) (\S+)\) ang=(\S+) (\S+)", text, re.M)
    if not m:
        return None
    return f"{m[1]} {m[2]} {m[3]}", f"{m[4]} {m[5]}"


def cmd_run(args):
    input_path = INPUTS / f"{args.input}.txt"
    if not input_path.exists():
        sys.exit(f"missing {input_path}; run `python harness/rjb.py inputs` first")
    if not (SERVER / args.exe).exists():
        sys.exit(f"missing server executable {SERVER / args.exe}")

    out = args.out or args.input
    result_dir = fresh_dir(RESULTS / out)
    DATA.mkdir(parents=True, exist_ok=True)
    shutil.copy2(input_path, DATA / input_path.name)

    n = len(read_input_file(input_path))
    per_trial = PRE_TICKS + args.settle + n + args.gap
    game_seconds = (SETUP_TICKS + args.trials * per_trial) / TICK_RATE / args.timescale
    timeout = args.startup_timeout + game_seconds * 1.5

    start = (args.start_pos, args.start_ang) if args.start_pos else None
    for r in range(args.restarts):
        name = f"{out}_r{r}"
        clear_outputs(name)
        write_job({
            "input": input_path.name, "out": name, "trials": args.trials,
            "settle": args.settle, "gap": args.gap, "timescale": args.timescale,
            "team": args.team, "health_reset": 0 if args.no_health_reset else 1,
            "quit": 1,
            "start_pos": start[0] if start else None,
            "start_ang": start[1] if start else None,
        })
        print(f"restart {r}: launching {args.exe} on {args.map} "
              f"({args.trials} x {n} ticks, timescale {args.timescale})", flush=True)
        seconds, timed_out = launch_server(args.exe, args.map, timeout, name)
        produced = collect_outputs(name, result_dir)
        job_path(name).unlink(missing_ok=True)
        print(f"  server ran {seconds:.1f} s, {len(produced)} files"
              + (" (TIMED OUT, killed)" if timed_out else ""), flush=True)
        summary = result_dir / f"{name}_summary.txt"
        done, error, _ = parse_summary(summary)
        if timed_out or not done:
            print(f"  job did not finish ({error}); see the console log in",
                  result_dir.relative_to(ROOT))
            break
        if start is None:
            start = read_start(summary)  # later restarts reuse the exact same start state

    compare_dir(result_dir)


# ---------------------------------------------------------------------------
# Timed runs
# ---------------------------------------------------------------------------

def vec(values):
    return " ".join(f"{v:.9g}" for v in values)


def load_task(path):
    task = json.loads(Path(path).read_text())
    for key in ("map", "start_pos", "start_ang"):
        if key not in task:
            sys.exit(f"task file {path} is missing '{key}'")
    return task


def evaluate(task, input_sets, mode="session", timescale=1000.0, out="eval", log=False,
             exe=SERVER_EXE, startup_timeout=120.0):
    """Play each input set on a task. Returns one result dict per input set, in order.

    Each result has: finished (bool), ticks (inputs applied before the bot was
    first inside the finish volume, or None), min_dist (closest approach to the
    finish volume), final (last position), start_tick and round_ok.

    Calls with different `out` names run side by side. Calls with the same `out`
    run one after another (see server_lock); a caller that reads the logs under
    results/<out> afterwards should hold a lock of its own around both, so that a
    later job with the same `out` cannot replace them first.
    """
    with server_lock(f"job_{out}"):
        return _evaluate(task, input_sets, mode, timescale, out, log, exe, startup_timeout)


def _evaluate(task, input_sets, mode, timescale, out, log, exe, startup_timeout):
    if mode not in ("session", "reload", "fresh"):
        raise ValueError(f"unknown mode {mode}")
    result_dir = fresh_dir(RESULTS / out)
    DATA.mkdir(parents=True, exist_ok=True)

    base = {
        "team": task.get("team", "red"),
        "start_pos": vec(task["start_pos"]),
        "start_ang": vec(task["start_ang"]),
        "start_vel": vec(task["start_vel"]) if "start_vel" in task else None,
        "finish_mins": vec(task["finish_mins"]) if "finish_mins" in task else None,
        "finish_maxs": vec(task["finish_maxs"]) if "finish_maxs" in task else None,
        "settle": task.get("settle", 133),
        # Ticks between back-to-back runs. A task sets "session_gap" when the map has
        # things that take longer than the default to return to rest (doors).
        "gap": task.get("session_gap", 200) if mode == "session" else 1,
        "reload": 1 if mode == "reload" else 0,
        "timescale": timescale,
        "health_reset": 1,
        "log": 1 if log else 0,
        "quit": 1,
    }

    count = len(input_sets)
    groups = [[i] for i in range(count)] if mode == "fresh" else [list(range(count))]
    results = []
    for indices in groups:
        name = out if mode != "fresh" else f"{out}_f{indices[0]:04d}"
        clear_outputs(name)
        files = []
        for k, i in enumerate(indices):
            path = DATA / f"{name}_{k:04d}.txt"
            write_input_file(path, input_sets[i])
            files.append(path)
        write_job(dict(base, out=name, batch=len(indices), batch_prefix=name))

        ticks = sum(len(input_sets[i]) + PRE_TICKS + base["settle"] + base["gap"] for i in indices)
        loads = len(indices) if mode == "reload" else 1
        ticks += loads * SETUP_TICKS
        timeout = startup_timeout + ticks / TICK_RATE / timescale * 1.5 + loads * 10.0
        seconds, timed_out = launch_server(exe, task["map"], timeout, name)

        collect_outputs(name, result_dir)
        job_path(name).unlink(missing_ok=True)
        for path in files:
            path.unlink(missing_ok=True)
        done, error, runs = parse_summary(result_dir / f"{name}_summary.txt")
        if timed_out or not done or len(runs) != len(indices):
            raise RuntimeError(f"job {name} failed after {seconds:.0f} s: "
                               f"timed_out={timed_out} error={error} runs={len(runs)}/{len(indices)}; "
                               f"see {result_dir}")
        for run in runs:
            run["seconds_for_job"] = seconds
        results.extend(runs)

    return results


def cmd_timed(args):
    task = load_task(args.task)
    paths = [Path(p) for p in args.inputs]
    input_sets = [read_input_file(p) for p in paths]
    out = args.out or f"timed_{Path(args.task).stem}_{args.mode}"
    started = time.time()
    results = evaluate(task, input_sets, mode=args.mode, timescale=args.timescale, out=out,
                       log=args.log, exe=args.exe)
    elapsed = time.time() - started
    print(f"task {Path(args.task).stem} on {task['map']}, mode {args.mode}, "
          f"{len(results)} runs in {elapsed:.1f} s")
    for path, result in zip(paths, results):
        if result["finished"]:
            seconds = result["ticks"] / TICK_RATE
            outcome = f"finished in {result['ticks']} ticks ({seconds:.3f} s)"
        else:
            outcome = f"did not finish, closest {result['min_dist']:.1f} units"
        flag = "" if result["round_ok"] else "  [round state changed]"
        print(f"  {path.name}: {outcome}, run started at tick {result['start_tick']}{flag}")


# ---------------------------------------------------------------------------
# Comparing logs
# ---------------------------------------------------------------------------

def load_log(path):
    """List of per-tick tuples with the absolute server tick dropped."""
    rows = []
    with open(path) as f:
        for line in f:
            parts = line.split()
            if parts:
                rows.append(tuple(parts[2:]))
    return rows


def bits_to_float(text):
    return struct.unpack("<f", struct.pack("<I", int(text, 16)))[0]


def read_states(path):
    """Per-tick states from a run log, as dicts with decoded values.

    State i is the state before input i is applied; the last one is the final state.
    """
    states = []
    with open(path) as f:
        for line in f:
            p = line.split()
            if not p:
                continue
            v = [bits_to_float(h) for h in p[2:10]]
            states.append({
                "tick": int(p[0]),
                "pos": v[0:3], "vel": v[3:6], "pitch": v[6], "yaw": v[7],
                "on_ground": bool(int(p[10], 16) & 1),
                "ducked": bool(int(p[10], 16) & 2),
                "health": int(p[11]), "clip": int(p[12]), "rockets_in_flight": int(p[13]),
                "rocket": [bits_to_float(h) for h in p[14:17]],   # one rocket; valid while in flight
            })
    return states


def describe_difference(a, b):
    notes = []
    for name, x, y in zip(FIELDS, a, b):
        if x == y:
            continue
        if name in FLOAT_FIELDS:
            fx, fy = bits_to_float(x), bits_to_float(y)
            notes.append(f"{name} {fx:.6f} vs {fy:.6f} (diff {abs(fx - fy):.3g})")
        else:
            notes.append(f"{name} {x} vs {y}")
    return "; ".join(notes)


def compare_dir(*result_dirs):
    """Compare every trial log in the given folders against the first one."""
    result_dirs = [Path(d) for d in result_dirs]
    logs = [p for d in result_dirs for p in sorted(d.glob("*_t[0-9]*.log"))]
    if not logs:
        print("no trial logs to compare in", ", ".join(str(d) for d in result_dirs))
        return False

    for summary in [p for d in result_dirs for p in sorted(d.glob("*_summary.txt"))]:
        _, _, runs = parse_summary(summary)
        rates = [r["ticks_played"] * 1000.0 / r["real_ms"] for r in runs if r["real_ms"] > 0]
        if rates:
            print(f"{summary.name}: {min(rates):.0f} to {max(rates):.0f} ticks per real second")
        bad = [str(r["run"]) for r in runs if not r["round_ok"]]
        if bad:
            print(f"WARNING {summary.name}: round state changed during trials {', '.join(bad)}")

    reference_path = logs[0]
    reference = load_log(reference_path)
    identical = 0
    for path in logs[1:]:
        rows = load_log(path)
        first = next((i for i, (a, b) in enumerate(zip(reference, rows)) if a != b), None)
        if first is None and len(rows) == len(reference):
            identical += 1
            continue
        if first is None:
            print(f"DIFF {path.name}: same prefix but {len(rows)} lines vs {len(reference)}")
            continue
        last = min(len(rows), len(reference)) - 1
        print(f"DIFF {path.name}: first differs at input {first}: "
              f"{describe_difference(reference[first], rows[first])}")
        print(f"     final state: {describe_difference(reference[last], rows[last]) or 'same'}")

    total = len(logs) - 1
    print(f"{identical} of {total} trials are bit-identical to {reference_path.name} "
          f"({len(reference)} logged states each)")
    return identical == total


def cmd_compare(args):
    ok = compare_dir(*args.dirs)
    sys.exit(0 if ok else 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("inputs", help="write the test input files").set_defaults(func=cmd_inputs)

    run = sub.add_parser("run", help="repeat one input file and compare the trials")
    run.add_argument("--input", required=True, help="name of a file in harness/inputs (no .txt)")
    run.add_argument("--out", help="result name (default: the input name)")
    run.add_argument("--trials", type=int, default=5)
    run.add_argument("--restarts", type=int, default=1)
    run.add_argument("--timescale", type=float, default=1.0)
    run.add_argument("--settle", type=int, default=133)
    run.add_argument("--gap", type=int, default=200)
    run.add_argument("--map", default="itemtest")
    run.add_argument("--team", default="red", choices=["red", "blue"])
    run.add_argument("--no-health-reset", action="store_true",
                     help="leave the bot's health to the map instead of setting 200 every tick")
    run.add_argument("--exe", default=SERVER_EXE)
    run.add_argument("--start-pos", help='"x y z"; default: where the bot first spawns')
    run.add_argument("--start-ang", default="0 0", help='"pitch yaw" used with --start-pos')
    run.add_argument("--startup-timeout", type=float, default=180.0)
    run.set_defaults(func=cmd_run)

    timed = sub.add_parser("timed", help="time input files on a task with a finish volume")
    timed.add_argument("--task", required=True, help="task file, e.g. tasks/jump_beef_gap1.json")
    timed.add_argument("--mode", default="fresh", choices=["session", "reload", "fresh"])
    timed.add_argument("--timescale", type=float, default=1000.0)
    timed.add_argument("--log", action="store_true", help="also write per-tick state logs")
    timed.add_argument("--out", help="result name")
    timed.add_argument("--exe", default=SERVER_EXE)
    timed.add_argument("inputs", nargs="+", help="input files to time")
    timed.set_defaults(func=cmd_timed)

    compare = sub.add_parser("compare", help="compare the trial logs in one or more results folders")
    compare.add_argument("dirs", nargs="+")
    compare.set_defaults(func=cmd_compare)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()

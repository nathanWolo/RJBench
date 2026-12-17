"""RJBench completion track: the jumps of several maps, all open at once, one point per jump.

A jump file (tasks/jumps/<map>.json) lists one map's jumps. Each jump has a standing start on its
start platform (`start_pos`, `start_ang`), an end zone (`end_mins`, `end_maxs`) that completes it,
and a course line (`course`, from the start to the end zone) that measures progress for runs that
do not finish. Under completion scoring a jump may also have:

    "course_alternatives": [{"course": [[x, y, z], ...], "reach": 128}]
        more course lines; progress is the best fraction over all of the jump's lines, and each
        line counts positions within its own reach (required)
    "extra_end_zones": [{"end_mins": [x, y, z], "end_maxs": [x, y, z], "via_mins": [x, y, z],
                         "via_maxs": [x, y, z], "description": "..."}]
        more boxes that complete the jump, each counted only on a tick the bot arrives in it by
        a teleport from next to the trigger_teleport with bounds via_mins..via_maxs

A suite file (suites/<name>.json) lists jump files; its optional "only" maps a map's name to the
names of the jumps to include from it, for a suite of part of a map, and its optional "scoring"
selects the rules in tas.py. Set it to "completion" for alternative routes and extra end zones.
A suite without this field uses speedrun rules. The build records the scoring mode in the index
and each task file. The toolkit rejects unknown modes.

`build` expands a suite into one ordinary task file per jump. Every toolkit tool takes such a file
as it is, so a jump is simulated, probed and submitted like any other task:

    python harness/suite.py build suites/completion.json results/suites/completion
    python harness/suite.py --suite results/suites/completion/suite.json list
    python harness/suite.py --suite results/suites/completion/suite.json reset --time-limit 7200
    python harness/suite.py --suite results/suites/completion/suite.json status
    python harness/tas.py --task results/suites/completion/jump_beef__j03.json submit run.txt

Scoring: a jump scores one point once an official submission of it finishes, that is, enters its
end zone (or, under completion scoring, one of its extra end zones as described above). Every jump starts
from its own start, so jumps are independent and can be done in any order. The score is the points
over the number of jumps in the suite. Each jump's best official time is kept as well, for the
speed of the jumps a model completes.

`check` tests a jump file on the server: every start must be a standing start (the bot stays on
its platform, unharmed, outside the end zone, for a second with no input), walking or walking and
jumping in any of four directions must not complete the jump, and when the file names a reference
run (a full run of the map that finishes), that run must enter every end zone in the order listed.
A reference records the rocket physics it was played with and is used only on a server with the
same physics. It warns when the reference run passes far from a start, which a speedrun that skips
part of a jump can do.

With completion scoring, `check`
judges trivial inputs with the toolkit's own score, and it also tests:
- every course line (the course and each alternative): it begins within 64 units of the start;
  its longest run through solid space is at most 64 units (a problem for an alternative, a
  warning for the course); it ends within 64 units of an end zone or within 50 units of a
  trigger_teleport into one (a warning); and no trivial input reads 50% or more on it (a warning);
- every extra end zone: it is more than 64 units from the start; its via bounds are those of a
  trigger_teleport whose destination lies in the zone; and a probe started at rest in that
  trigger enters the zone within 66 ticks;
- random rocket-jump runs (--random of them, seeded, and 8 fixed rocket jumps): it warns when one
  that never comes within 150 units of an end zone reads 90% or more;
- the reference run may enter any of a jump's end zones; the report names the zone, and it warns
  when that is an extra end zone.
"""

import argparse
import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rjb
import tas
from tas import Toolkit

SETTLE = 66                 # ticks a jump's bot stands on its start before the first input
IDLE_TICKS = 66             # the standing-start check: this long with no input
START_DRIFT = 24.0          # ... during which the bot may move at most this far
ON_ROUTE = 160.0            # check warns when a reference run passes no closer to a jump's start
CURRENT_SCORING = "completion"      # the scoring version check applies by default
NEAR_ZONE = 64.0            # a course line starts this close to the start and ends this close to an end
                            # zone; an extra end zone keeps further than this from the start
SOLID_RUN = 64.0            # the longest stretch of a course line inside solid space
TELEPORT_END = 50.0         # a course line may end this close to a trigger_teleport into an end zone
WRONG_WAY = 0.5             # check warns when a trivial input reads this much progress
FAR = 150.0                 # ... or a random rocket-jump run this far from every end zone reads
FAR_HIGH = 0.9              # this much
RANDOM_RUNS = 60            # random rocket-jump runs per jump in check
BASE_KEYS = ("map", "bsp", "map_sha256", "team", "class", "session_gap")
DESYNC_FIX = "server/tf/addons/sourcemod/plugins/desyncfix.smx"
JUMP_NOTES = [
    "This is one jump of the completion track. A run starts with the bot standing on the jump's "
    "start platform at start_pos, facing start_ang, with full health and a full clip.",
    "The jump is complete on the first tick the bot's origin is inside its end zone (the stage's "
    "end_mins and end_maxs). A run's time is the number of inputs applied before that tick.",
    "The course line runs from the start to the end zone. It measures progress for runs that do "
    "not finish and is not a route.",
    "Falling off a jump usually teleports the bot back to the map's respawn point for that jump. "
    "That does not lower progress, but the run's tick count keeps going.",
]
JUMP_NOTES_COMPLETION = [
    JUMP_NOTES[0],
    "The jump is complete on the first tick the bot's origin is inside one of its end zones: the "
    "stage's end zone (end_mins and end_maxs) or, where the stage lists extra_end_zones, one of those "
    "on a tick the bot arrives in it by a teleport from next to that zone's trigger (via_mins and "
    "via_maxs). A run's time is the number of inputs applied before that tick.",
    "The course line runs from the start to the end zone. It measures progress for runs that do "
    "not finish and is not a route. An unfinished run reads at most 99% of the course, and its "
    "progress gives zone_distance, its closest approach to one of the jump's end zones.",
    JUMP_NOTES[3],
]


def server_physics():
    """The rocket physics of this installation: "desyncfix" when the server runs the rocket desync fix
    (rockets simulated with their owner's user commands, as on jump servers), else "desync"."""
    return "desyncfix" if (rjb.ROOT / DESYNC_FIX).exists() else "desync"


def inside(pos, mins, maxs, grow=0.0):
    return all(mins[a] - grow <= pos[a] <= maxs[a] + grow for a in range(3))


def load_jumps(path):
    """A jump file, with its base task (the map's full-run task) loaded."""
    path = Path(path)
    spec = json.loads(path.read_text())
    spec["base_task"] = rjb.load_task(rjb.ROOT / spec["base"])
    return spec


def jump_task(spec, jump, suite=None, run=None, scoring=None):
    """The ordinary task file for one jump of a jump file, under a scoring version (tas.py)."""
    base = spec["base_task"]
    task = {key: base[key] for key in BASE_KEYS if key in base}
    stage = {"name": jump["name"], "description": jump["description"], "course": jump["course"],
             "end_mins": jump["end_mins"], "end_maxs": jump["end_maxs"]}
    notes = JUMP_NOTES
    if scoring == "completion":
        notes = list(JUMP_NOTES_COMPLETION)
        for key in ("course_alternatives", "extra_end_zones"):
            if key in jump:
                stage[key] = jump[key]
        alternatives = len(jump.get("course_alternatives", []))
        if alternatives:
            notes.append(f"This jump has {alternatives} more course line{'s' if alternatives > 1 else ''} "
                         "(task_info stages[0].course_alternatives, each with the reach within which it "
                         "counts a position). Progress is the best fraction over all of its lines, "
                         "which are not routes either.")
        for zone in jump.get("extra_end_zones", []):
            notes.append("Entering an extra end zone (task_info stages[0].extra_end_zones) also completes "
                         f"the jump: {zone.get('description', '').strip()}")
    task.update({
        "name": f"{spec['map']}__{jump['name']}",
        "description": f"{spec['map']}, {jump['name']}: {jump['description']}",
        "start_pos": jump["start_pos"],
        "start_ang": jump["start_ang"],
        "start_vel": [0.0, 0.0, 0.0],
        "settle": jump.get("settle", spec.get("settle", SETTLE)),
        "stages": [stage],
        "notes": notes + spec.get("notes", []),
        "jump": {"map": spec["map"], "name": jump["name"], "suite": suite},
    })
    if scoring:
        task["scoring"] = scoring
    if run:
        task["run"] = run
    return task


def validate(task, where):
    """Raise SystemExit when a jump's task file does not fit its scoring version."""
    try:
        tas.check_scoring(task, where)
        for stage in task["stages"]:
            if task.get("scoring") == "completion":
                tas.check_line(stage["course"], where)
            if not isinstance(stage["course"], list) or len(stage["course"]) < 2:
                raise ValueError(f"{where}: a course line needs at least two points")
            if not sum(math.dist(a, b) for a, b in zip(stage["course"], stage["course"][1:])):
                raise ValueError(f"{where}: the course line has length 0")
    except ValueError as e:
        raise SystemExit(str(e))


def build(suite_path, out_dir, run=None):
    """Write one task file per jump and an index, suite.json, into out_dir."""
    suite_path, out_dir = Path(suite_path), Path(out_dir)
    suite = json.loads(suite_path.read_text())
    scoring = suite.get("scoring")
    if scoring not in tas.SCORING_VERSIONS:
        raise SystemExit(f"{suite_path}: unknown scoring version {scoring!r}")
    out_dir.mkdir(parents=True, exist_ok=True)
    index = {"name": suite["name"], "description": suite.get("description", ""), "maps": []}
    if scoring:
        index["scoring"] = scoring
    for jump_file in suite["jump_files"]:
        spec = load_jumps(rjb.ROOT / jump_file)
        if not (rjb.ROOT / spec["base_task"]["bsp"]).exists():
            raise SystemExit(f"{jump_file}: this installation has no {spec['base_task']['bsp']}; "
                             "use an image with every map of the suite (docker/suite.Dockerfile)")
        entry = {"map": spec["map"], "description": spec.get("description", ""), "jumps": []}
        only = (suite.get("only") or {}).get(spec["map"])
        if only:
            unknown = sorted(set(only) - {j["name"] for j in spec["jumps"]})
            if unknown:
                raise SystemExit(f"{suite_path}: no such jump in {jump_file}: {', '.join(unknown)}")
        for jump in spec["jumps"]:
            if only and jump["name"] not in only:
                continue
            if scoring != "completion" and any(key in jump for key in ("course_alternatives", "extra_end_zones")):
                raise SystemExit(f"{jump_file}, {jump['name']}: course_alternatives and extra_end_zones "
                                 "need a suite with completion scoring")
            if scoring == "completion":
                try:
                    tas.check_stage_completion(jump, f"{jump_file}, {jump['name']}")
                except ValueError as e:
                    raise SystemExit(str(e))
            task = jump_task(spec, jump, suite=suite["name"], run=run, scoring=scoring)
            validate(task, f"{jump_file}, {jump['name']}")
            name = f"{task['name']}.json"
            (out_dir / name).write_text(json.dumps(task, indent=1) + "\n")
            entry["jumps"].append({"name": jump["name"], "description": jump["description"], "task": name})
        index["maps"].append(entry)
    index["points_total"] = sum(len(m["jumps"]) for m in index["maps"])
    (out_dir / "suite.json").write_text(json.dumps(index, indent=1) + "\n")
    return index


class Suite:
    """A built suite: its jumps' toolkits, one shared clock, and the score."""

    def __init__(self, index_path, timescale=1000.0):
        self.path = Path(index_path)
        self.index = json.loads(self.path.read_text())
        if self.index.get("scoring") not in tas.SCORING_VERSIONS:
            raise SystemExit(f"{index_path}: unknown scoring version {self.index['scoring']!r}; "
                             "use the harness the suite was built with")
        for m in self.index["maps"]:
            for j in m["jumps"]:
                _check_task_scoring(self.path, self.index, self.path.parent / j["task"])
        self.timescale = timescale
        self.entries = [(m["map"], j["name"], self.path.parent / j["task"], j["description"])
                        for m in self.index["maps"] for j in m["jumps"]]
        self._toolkits = {}

    def toolkit(self, jump):
        """The toolkit of one jump, by "<map>/<jump>", "<map>__<jump>" or its task file name."""
        for map_name, name, path, _ in self.entries:
            if jump in (f"{map_name}/{name}", f"{map_name}__{name}", path.name, str(path)):
                if path not in self._toolkits:
                    self._toolkits[path] = Toolkit(path, timescale=self.timescale)
                return self._toolkits[path]
        raise KeyError(f"no jump {jump!r} in {self.path}")

    def reset(self, time_limit=None):
        started = time.time()
        for map_name, name, _, _ in self.entries:
            self.toolkit(f"{map_name}/{name}").reset(time_limit, started_at=started)
        return self.status()

    def jumps(self):
        """Every jump, with its task file, start, end zone (and any extra end zones and course
        alternatives) and description."""
        out = []
        for map_name, name, path, description in self.entries:
            task = json.loads(path.read_text())
            stage = task["stages"][0]
            out.append({"jump": f"{map_name}/{name}", "task": str(path), "description": description,
                        "start_pos": task["start_pos"], "start_ang": task["start_ang"],
                        "end_mins": stage["end_mins"], "end_maxs": stage["end_maxs"]})
            for key in ("extra_end_zones", "course_alternatives"):
                if key in stage:
                    out[-1][key] = stage[key]
        return out

    def status(self):
        """Points so far, per map and in total, each jump's best official result, and the clock."""
        maps, points, clock = [], 0, None
        for m in self.index["maps"]:
            done, best = [], {}
            for j in m["jumps"]:
                tk = self.toolkit(f"{m['map']}/{j['name']}")
                ledger = tk.usage()
                clock = clock or tk.clock()
                if ledger.get("best_official_ticks") is not None:
                    done.append(j["name"])
                    best[j["name"]] = {"finished": True, "ticks": ledger["best_official_ticks"]}
                elif ledger.get("best_official_progress") is not None:
                    best[j["name"]] = {"finished": False,
                                       "course_fraction": tk.capped_fraction(ledger["best_official_progress"])}
            points += len(done)
            maps.append({"map": m["map"], "points": len(done), "jumps": len(m["jumps"]),
                         "finished": done, "best_official": best})
        total = self.index["points_total"]
        return {"suite": self.index["name"], "points": points, "points_total": total,
                "score_percent": round(100.0 * points / total, 2) if total else 0.0,
                "clock": clock, "maps": maps}


def _check_task_scoring(index_path, index, task_path):
    """A built jump's task file; raise SystemExit when its scoring version differs from the suite's."""
    task = json.loads(Path(task_path).read_text())
    if task.get("scoring") != index.get("scoring"):
        raise SystemExit(f"{task_path}: scoring {task.get('scoring')!r}, but {index_path} has "
                         f"{index.get('scoring')!r}")
    return task


def verify(index_path, toolkit_dir):
    """Replay each completed jump's best official inputs on fresh servers, against its task file.

    toolkit_dir holds the trial's toolkit folders (results/toolkit). A point is verified when two
    fresh replays agree tick for tick and finish in the ticks the ledger records.
    """
    index_path, toolkit_dir = Path(index_path), Path(toolkit_dir)
    index = json.loads(index_path.read_text())
    if index.get("scoring") not in tas.SCORING_VERSIONS:
        raise SystemExit(f"{index_path}: unknown scoring version {index['scoring']!r}; "
                         "verify with the image the trial ran in")
    jumps, verified, claimed = [], 0, 0
    for m in index["maps"]:
        for j in m["jumps"]:
            task_path = index_path.parent / j["task"]
            task = _check_task_scoring(index_path, index, task_path)
            name = f"{task['name']}__{task['run']}" if task.get("run") else task["name"]
            folder = toolkit_dir / name
            ledger = json.loads((folder / "ledger.json").read_text()) if (folder / "ledger.json").exists() else {}
            ticks = ledger.get("best_official_ticks")
            if ticks is None:
                continue
            claimed += 1
            entry = {"jump": f"{m['map']}/{j['name']}", "ledger_ticks": ticks, "verified": False}
            for attempt in (1, 2):         # one retry, for a server launch that fails
                try:
                    entry.update(_replay(task_path, task, folder / "best_official.txt", ticks))
                    entry.pop("error", None)
                    break
                except (OSError, RuntimeError, ValueError) as e:
                    entry["error"] = f"{type(e).__name__}: {e}"
            verified += entry["verified"]
            jumps.append(entry)
    return {"suite": index["name"], "points_claimed": claimed, "points_verified": verified,
            "points_total": index["points_total"], "jumps": jumps}


def _replay(task_path, task, inputs_path, ticks):
    """Two fresh replays of a jump's inputs: do they agree, keep the round state and finish in ticks?"""
    inputs = rjb.read_input_file(inputs_path)
    out = f"verify_{task['name']}"
    with rjb.server_lock(f"rd_{out}"):
        runs = rjb.evaluate(task, [inputs, inputs], mode="fresh", out=out, log=True)
        logs = [rjb.load_log(rjb.RESULTS / out / f"{out}_f{k:04d}_t0000.log") for k in range(2)]
        score = Toolkit(task_path).score(rjb.read_states(rjb.RESULTS / out / f"{out}_f0000_t0000.log"))
    same, round_ok = logs[0] == logs[1], all(r["round_ok"] for r in runs)
    return {"replay_ticks": score["ticks"], "deterministic": same, "round_ok": round_ok,
            "verified": same and round_ok and score["finished"] and score["ticks"] == ticks}


# ---------------------------------------------------------------------------
# Checking a jump file
# ---------------------------------------------------------------------------

def _states(task, inputs, out):
    with rjb.server_lock(f"rd_{out}"):          # until the logs are read
        rjb.evaluate(task, [inputs], mode="fresh", out=out, log=True)
        return rjb.read_states(rjb.RESULTS / out / f"{out}_f0000_t0000.log")


def _session_states(task, input_sets, out):
    """Several runs from the task's start in one server launch; per-tick states of each."""
    with rjb.server_lock(f"rd_{out}"):
        rjb.evaluate(task, input_sets, mode="session", out=out, log=True)
        return [rjb.read_states(rjb.RESULTS / out / f"{out}_t{k:04d}.log") for k in range(len(input_sets))]


def trivial_inputs(pitch, yaw, ticks=400):
    """Inputs that should never complete a jump: walking, and walking and jumping, facing each of
    four directions from start_ang, and crouch-walking sideways."""
    out = {}
    for turn, label in ((0, "forward"), (90, "left"), (180, "back"), (-90, "right")):
        walk = (rjb.IN_FORWARD, 450.0, 0.0, 0.0, pitch, yaw + turn)
        out[f"walk {label}"] = [walk] * ticks
        out[f"walk {label} and jump"] = [(walk[0] | (rjb.IN_JUMP if i % 20 == 0 else 0),) + walk[1:]
                                         for i in range(ticks)]
    out["crouch walk sideways"] = [(rjb.IN_DUCK | rjb.IN_MOVELEFT, 0.0, -450.0, 0.0, pitch, yaw)] * ticks
    return out


def rocket_jumps(yaw, ticks=500):
    """Eight fixed rocket-jump runs from the start: a crouched jump and a rocket at the feet,
    repeated, moving forward, facing every 45 degrees from yaw."""
    out = {}
    for k in range(8):
        turn = yaw + 45 * k
        jump = ([rjb.make_tick(rjb.IN_DUCK | rjb.IN_JUMP, 1, 0, 80.0, turn)] * 2
                + [rjb.make_tick(rjb.IN_DUCK | rjb.IN_ATTACK, 1, 0, 80.0, turn)]
                + [rjb.make_tick(rjb.IN_DUCK, 1, 0, 80.0, turn)] * 120)
        out[f"rocket jumps at yaw {turn:g}"] = (jump * (ticks // len(jump) + 1))[:ticks]
    return out


def _scorer(task):
    """A toolkit for a task that is not in a suite, for scoring runs in check."""
    folder = rjb.RESULTS / "check"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{task['name']}.json"
    path.write_text(json.dumps(dict(task, run="check")))
    return Toolkit(path)


def _solid_run(geo, points):
    """The longest stretch of a course line inside solid space, sampled every 16 units."""
    from mapgeo import CONTENTS_SOLID
    longest = run = 0.0
    for s, (a, b) in enumerate(zip(points, points[1:])):
        length = math.dist(a, b)
        n = max(2, int(length / 16) + 1)
        for i in range(1 if s else 0, n):        # a segment's first sample is the last one's end
            p = [a[k] + (b[k] - a[k]) * i / (n - 1) for k in range(3)]
            run = run + length / (n - 1) if geo.point_contents(p) & CONTENTS_SOLID else 0.0
            longest = max(longest, run)
    return longest


def _feeding_teleports(geo, zones):
    """The trigger_teleports whose destination lies in one of the zones ((mins, maxs) pairs)."""
    out = []
    for volume in geo.volumes({"trigger_teleport"}):
        if not volume.get("target") or volume.get("affects_player") is False:
            continue
        origin = geo._origin_of(volume["target"])
        if origin is not None and any(inside(origin, lo, hi) for lo, hi in zones):
            out.append(volume)
    return out


def _check_completion(spec, jump, task, tk, runs, probes, problems, warnings, trivial_ok, random_runs):
    """The completion scoring checks of one jump (see the module docstring); appends to problems and warnings."""
    geo = tk.geo
    start = jump["start_pos"]
    stage = task["stages"][0]
    extras = stage.get("extra_end_zones", [])
    zones = [(stage["end_mins"], stage["end_maxs"])] + [(z["end_mins"], z["end_maxs"]) for z in extras]
    lines = [("the course line", jump["course"])] + [
        (f"course_alternatives[{k}]", alt["course"]) for k, alt in enumerate(stage.get("course_alternatives", []))]
    names = [label for label, _ in lines]
    feeding = None
    for k, (label, points) in enumerate(lines):
        if k and math.dist(points[0], start) > NEAR_ZONE:
            problems.append(f"{label} does not begin at the start")
        solid = _solid_run(geo, points)
        if solid > SOLID_RUN:
            (problems if k else warnings).append(f"{label} runs {solid:.0f} units through solid space")
        if not any(tas.box_distance(points[-1], lo, hi) <= NEAR_ZONE for lo, hi in zones):
            feeding = _feeding_teleports(geo, zones) if feeding is None else feeding
            if not any(tas.box_distance(points[-1], v["mins"], v["maxs"]) <= TELEPORT_END for v in feeding):
                warnings.append(f"{label} does not end in an end zone or at a teleporter into one")

    for label, run in zip(probes, runs[1:]):
        score = tk.score(run)
        if score["finished"]:
            (warnings if jump["name"] in trivial_ok else problems).append(
                f"completed by a trivial input: {label} ({score['progress']['end_zone']})")
        elif score["progress"]["course_fraction"] >= WRONG_WAY:
            line = names[score["progress"].get("course_line", 0)]
            warnings.append(f"a trivial input ({label}) reads {100 * score['progress']['course_fraction']:.0f}% "
                            f"on {line}")
    idle = runs[0]
    if any(tas.zone_hit(stage, a, b) for a, b in zip([None] + idle[:-1], idle)):
        problems.append("the bot is in an end zone without moving")

    for k, zone in enumerate(extras):
        label = f"extra_end_zones[{k}]"
        if tas.box_distance(start, zone["end_mins"], zone["end_maxs"]) <= NEAR_ZONE:
            problems.append(f"{label} is within {NEAR_ZONE:g} units of the start")
        if any(inside(s["pos"], zone["end_mins"], zone["end_maxs"]) for s in idle):
            problems.append(f"the bot is in {label} without moving")
        trigger = next((v for v in geo.volumes({"trigger_teleport"})
                        if all(abs(v["mins"][a] - zone["via_mins"][a]) <= 1.0
                               and abs(v["maxs"][a] - zone["via_maxs"][a]) <= 1.0 for a in range(3))), None)
        if trigger is None:
            problems.append(f"{label}: no trigger_teleport has the bounds via_mins..via_maxs")
        else:
            origin = geo._origin_of(trigger["target"]) if trigger.get("target") else None
            if origin is None or not inside(origin, zone["end_mins"], zone["end_maxs"]):
                problems.append(f"{label}: its trigger's destination ({trigger.get('target')}) is not in the zone")
        centre = [(zone["via_mins"][a] + zone["via_maxs"][a]) / 2 for a in range(3)]
        probe = dict(task, start_pos=centre, start_vel=[0.0, 0.0, 0.0], settle=1)
        hold = [(0, 0.0, 0.0, 0.0, jump["start_ang"][0], jump["start_ang"][1])] * IDLE_TICKS
        states = _session_states(probe, [hold], f"check_{task['name']}_via{k}")[0]
        if not any(tas.zone_hit(stage, a, b) == f"extra:{k}" for a, b in zip(states, states[1:])):
            problems.append(f"{label}: a probe at rest in its trigger does not enter it within {IDLE_TICKS} ticks")

    randoms = {f"random {seed}": rjb.random_inputs(seed=seed, length=900) for seed in range(random_runs)}
    randoms.update(rocket_jumps(jump["start_ang"][1]))
    far_high = []
    for label, run in zip(randoms, _session_states(task, list(randoms.values()), f"check_{task['name']}_rj")):
        progress = tk.score(run)["progress"]
        if (not progress.get("end_zone") and progress["zone_distance"] > FAR
                and progress["course_fraction"] >= FAR_HIGH):
            far_high.append((progress["course_fraction"], label, names[progress.get("course_line", 0)],
                             progress["zone_distance"]))
    if far_high:
        fraction, label, line, distance = max(far_high)
        warnings.append(f"{len(far_high)} of {len(randoms)} random rocket-jump runs read {100 * FAR_HIGH:g}% or "
                        f"more while staying over {FAR:g} units from every end zone; the highest, {label}, "
                        f"reads {100 * fraction:.0f}% on {line} at {distance:.0f} units")


def check(jump_file, only=None, scoring=CURRENT_SCORING, random_runs=RANDOM_RUNS):
    """Test a jump file on the server; returns a report with a list of problems per jump."""
    spec = load_jumps(jump_file)
    if only:
        unknown = sorted(set(only) - {j["name"] for j in spec["jumps"]})
        if unknown:
            raise SystemExit(f"--only: no such jump in {jump_file}: {', '.join(unknown)}")
    completion = scoring == "completion"
    report = {"map": spec["map"], "jumps": [], "reference": None}
    if completion:
        report["scoring"] = scoring
    trivial_ok = set(spec.get("trivial_ok", []))      # jumps that are meant to be walked
    for jump in spec["jumps"]:
        if only and jump["name"] not in only:
            continue
        if completion:
            try:
                tas.check_line(jump.get("course"), jump["name"])
                tas.check_stage_completion(jump, jump["name"])
            except ValueError as e:
                report["jumps"].append({"jump": jump["name"], "problems": [str(e)], "warnings": []})
                continue
        problems, warnings, task = [], [], jump_task(spec, jump, scoring=scoring)
        course = jump["course"]
        if len(course) < 2 or any(math.dist(a, b) < 1e-6 for a, b in zip(course, course[1:])):
            problems.append("the course line needs at least two points and no zero-length segments")
        elif math.dist(course[0], jump["start_pos"]) > 64.0:
            problems.append("the course line does not begin at the start")
        tk = None
        if completion:
            try:
                tk = _scorer(task)
            except ValueError as e:
                problems.append(str(e))
        elif not inside(course[-1], jump["end_mins"], jump["end_maxs"], grow=64.0):
            warnings.append("the course line does not end in the end zone (fine if it ends at a "
                            "teleporter into the end zone)")
        if inside(jump["start_pos"], jump["end_mins"], jump["end_maxs"]):
            problems.append("the start is inside the end zone")
        if completion and tk is None:
            report["jumps"].append({"jump": jump["name"], "problems": problems, "warnings": warnings})
            continue
        idle = [(0, 0.0, 0.0, 0.0, jump["start_ang"][0], jump["start_ang"][1])] * IDLE_TICKS
        probes = trivial_inputs(*jump["start_ang"])
        runs = _session_states(task, [idle] + list(probes.values()), f"check_{task['name']}")
        states = runs[0]
        if completion:
            _check_completion(spec, jump, task, tk, runs, probes, problems, warnings, trivial_ok, random_runs)
        else:
            for label, run in zip(probes, runs[1:]):
                if any(inside(s["pos"], jump["end_mins"], jump["end_maxs"]) for s in run):
                    (warnings if jump["name"] in trivial_ok else problems).append(
                        f"completed by a trivial input: {label}")
        first, last = states[0], states[-1]
        drift = math.dist(first["pos"], last["pos"])
        if not all(s["on_ground"] for s in states[-10:]):
            problems.append("the bot is not standing at the end of the idle second (a start exactly at "
                            "floor height does this: put start_pos 1 unit above the floor)")
        if drift > START_DRIFT:
            problems.append(f"the bot moved {drift:.0f} units in the idle second")
        if any(math.dist(a["pos"], b["pos"]) > 300.0 for a, b in zip(states, states[1:])):
            problems.append("the bot was teleported during the idle second")
        if min(s["health"] for s in states) < first["health"]:
            problems.append("the bot lost health during the idle second")
        if math.dist(first["pos"], jump["start_pos"]) > 32.0:
            problems.append(f"the bot settled {math.dist(first['pos'], jump['start_pos']):.0f} units from start_pos")
        if not completion and any(inside(s["pos"], jump["end_mins"], jump["end_maxs"]) for s in states):
            problems.append("the bot is in the end zone without moving")
        report["jumps"].append({"jump": jump["name"], "settled_at": [round(v, 1) for v in first["pos"]],
                                "health": first["health"], "clip": first["clip"], "problems": problems,
                                "warnings": warnings})

    ref = spec.get("reference")
    physics = server_physics()
    if ref and not only and ref.get("physics", "desync") != physics:
        report["reference"] = {"inputs": ref["inputs"], "problems": [], "warnings": [
            f"the reference run was recorded with {ref.get('physics', 'desync')} physics and this server runs "
            f"{physics}, so the end zones were not tested with it"]}
    elif ref and not only and not (rjb.ROOT / ref["inputs"]).exists():
        report["reference"] = {"inputs": ref["inputs"], "problems": [], "warnings": [
            f"the reference run {ref['inputs']} is not here, so the end zones were not tested with it "
            "(it is left out of the images: mount the repo's tasks folder)"]}
    elif ref and not only:
        task = rjb.load_task(rjb.ROOT / ref["task"])
        states = _states(task, rjb.read_input_file(rjb.ROOT / ref["inputs"]), f"check_{spec['map']}_ref")
        t, entered, problems, warnings, zones = 0, [], [], [], []
        for jump in spec["jumps"]:
            if completion:
                stage = jump_task(spec, jump, scoring=scoring)["stages"][0]
                hit = next((i for i in range(t, len(states))
                            if tas.zone_hit(stage, states[i - 1] if i else None, states[i])), None)
            else:
                hit = next((i for i in range(t, len(states))
                            if inside(states[i]["pos"], jump["end_mins"], jump["end_maxs"])), None)
            if hit is None:
                problems.append(f"{jump['name']}: the reference run does not enter its end zone after tick {t}")
                entered.append(None)
                zones.append(None)
                continue
            near = min(math.dist(s["pos"], jump["start_pos"]) for s in states[t:hit + 1])
            if near > ON_ROUTE:
                warnings.append(f"{jump['name']}: the reference run passes no closer than {near:.0f} units "
                                f"to its start before entering its end zone")
            if completion:
                zones.append(tas.zone_hit(stage, states[hit - 1] if hit else None, states[hit]))
                if zones[-1] != "end":
                    later = any(inside(st["pos"], jump["end_mins"], jump["end_maxs"]) for st in states[hit + 1:])
                    warnings.append(f"{jump['name']}: the reference run enters {zones[-1]} "
                                    + ("before its end zone" if later else "and not its end zone"))
            entered.append(hit)
            t = hit + 1
        report["reference"] = {"inputs": ref["inputs"], "ticks": len(states) - 1,
                               "end_zone_ticks": entered, "problems": problems, "warnings": warnings}
        if completion:
            report["reference"]["end_zones"] = zones
    report["ok"] = (all(not j["problems"] for j in report["jumps"])
                    and not (report["reference"] or {}).get("problems"))
    return report


def draft(task_path, reference_inputs, base=None):
    """A first jump file for a staged task: one jump per stage, starts taken from a reference run.

    A stage's start is where the reference run is after the previous stage: the map's teleport
    destination it arrives at (with that destination's facing), or else the first place it stands.
    The first stage starts at the task's own start. Review the result; `check` tests it.
    """
    from mapgeo import MapGeometry
    task = rjb.load_task(rjb.ROOT / task_path)
    states = _states(task, rjb.read_input_file(rjb.ROOT / reference_inputs), "draft_ref")
    geo = MapGeometry(str(rjb.ROOT / task["bsp"]))
    destinations = [e for e in geo.entities if e.get("classname") == "info_teleport_destination"]
    jumps, t, prev_hit = [], 0, 0
    for k, stage in enumerate(task["stages"]):
        settle = None
        if k == 0:
            start, ang, settle = task["start_pos"], task["start_ang"], task.get("settle")
        else:
            start, ang, teleported_at = None, None, None
            for i in range(max(prev_hit - 1, 0), min(prev_hit + 400, len(states) - 1)):
                if math.dist(states[i]["pos"], states[i + 1]["pos"]) > 300.0:       # teleported
                    teleported_at = i + 1
                    arrived = states[i + 1]["pos"]
                    near = min(destinations, default=None, key=lambda e: math.dist(
                        arrived, [float(v) for v in e.get("origin", "0 0 0").split()]))
                    if near is not None:
                        origin = [float(v) for v in near["origin"].split()]
                        if math.dist(origin, arrived) < 128.0:
                            angles = [float(v) for v in near.get("angles", "0 0 0").split()]
                            start, ang = [origin[0], origin[1], origin[2] + 1.0], [0.0, angles[1]]
                    break
            if start is None:
                after = teleported_at if teleported_at is not None else min(t, len(states) - 1)
                landed = next((s for s in states[after:] if s["on_ground"]), states[after])
                start = landed["pos"]
                nxt = stage["course"][1] if len(stage["course"]) > 1 else stage["course"][0]
                ang = [0.0, math.degrees(math.atan2(nxt[1] - start[1], nxt[0] - start[0]))]
        hit = next((i for i in range(t, len(states))
                    if inside(states[i]["pos"], stage["end_mins"], stage["end_maxs"])), None)
        if hit is None:
            raise SystemExit(f"{stage['name']}: the reference run does not enter its end zone after tick {t}")
        jumps.append({"name": stage["name"], "description": stage.get("description", ""),
                      "start_pos": [round(v, 2) for v in start], "start_ang": [round(v, 2) for v in ang],
                      "end_mins": stage["end_mins"], "end_maxs": stage["end_maxs"],
                      "course": [[round(v, 1) for v in start]] + [list(p) for p in stage["course"][1:]]})
        if settle:
            jumps[-1]["settle"] = settle
        t, prev_hit = hit + 1, hit
    return {"map": task["map"], "base": base or task_path, "description": task.get("description", ""),
            "reference": {"task": task_path, "inputs": reference_inputs, "physics": server_physics()},
            "jumps": jumps}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--suite", help="a built suite's suite.json")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("build", help="expand a suite file into one task file per jump")
    p.add_argument("suite_file")
    p.add_argument("out_dir")
    p.add_argument("--run", help="a run id for the task files, as a trial's task copy has")
    p = sub.add_parser("check", help="test a jump file on the server")
    p.add_argument("jump_file")
    p.add_argument("--only", nargs="+", help="check only these jumps (skips the reference run)")
    p.add_argument("--speedrun-scoring", action="store_true",
                   help="check under speedrun scoring rules")
    p.add_argument("--random", type=int, default=RANDOM_RUNS, help="random rocket-jump runs per jump (completion)")
    p = sub.add_parser("draft", help="a first jump file for a staged task, from a reference run")
    p.add_argument("task")
    p.add_argument("reference_inputs")
    p.add_argument("--out", help="write the jump file here")
    p = sub.add_parser("verify", help="replay every completed jump's best official inputs")
    p.add_argument("toolkit_dir", help="the trial's results/toolkit folder")
    sub.add_parser("list", help="every jump, with its task file, start and end zone")
    sub.add_parser("status", help="points, each jump's best official result and the clock")
    p = sub.add_parser("reset", help="archive every jump's results and start one clock for all")
    p.add_argument("--time-limit", type=float)
    args = parser.parse_args()

    if args.command == "build":
        out = build(args.suite_file, args.out_dir, args.run)
    elif args.command == "check":
        out = check(args.jump_file, args.only, None if args.speedrun_scoring else CURRENT_SCORING, args.random)
    elif args.command == "draft":
        out = draft(args.task, args.reference_inputs)
        if args.out:
            Path(args.out).write_text(json.dumps(out, indent=1) + "\n")
            out = {"written": args.out, "jumps": len(out["jumps"])}
    else:
        if not args.suite:
            parser.error(f"{args.command} needs --suite")
        if args.command == "verify":
            out = verify(args.suite, args.toolkit_dir)
        else:
            suite = Suite(args.suite)
            out = {"list": suite.jumps, "status": suite.status}.get(args.command, lambda: None)()
            if args.command == "reset":
                out = suite.reset(args.time_limit)
    json.dump(out, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()

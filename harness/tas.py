"""RJBench toolkit: the fixed set of tools a model (or a person) gets for a task.

As a library:

    from tas import Toolkit
    tk = Toolkit("tasks/jump_beef_gap1.json")
    tk.task_info()                                   # start, finish volume, usage so far
    tk.status()                                      # time left, best results, plateau window
    tk.map_entities()                                # respawn points, triggers, regen zones, water
    tk.trace([1584, 3024, -2816], [600, 3024, -2816], hull="stand")
    tk.render([1700, 3024, -2832], [15, 180])        # perspective image -> PNG path
    tk.render_top([900, 3024, -2832], 1800)          # top view -> PNG path
    tk.render_section("y", 3024, [300, 3024, -2500], 3200)   # cross-section -> PNG path
    result = tk.simulate(inputs)                     # one run, with its full trajectory
    results = tk.simulate_batch([inputs_a, inputs_b])
    tk.simulate(inputs, start={"pos": [...], "ang": [pitch, yaw], "vel": [...]})   # probe
    tk.plot_run(result)                              # trajectory over the map -> PNG paths
    tk.submit(inputs)                                # official result, from fresh server launches

Ranking: a run that finishes is ranked by its ticks (fewer is better). A run that does
not finish ranks below every run that does, by its course progress (more is better):
how far along the task's course line (start, checkpoints, finish) the bot got.

Speedrun tasks omit "scoring". Tasks with "scoring": "completion" support these stage fields:
- course_alternatives: more course lines, [{"course": [[x, y, z], ...], "reach": units}].
  Progress is the best fraction over the stage's lines, in units of its own course line.
- extra_end_zones: more boxes that complete the stage, [{"end_mins", "end_maxs",
  "via_mins", "via_maxs", "description"}]. One counts only on a tick the bot arrives in it
  by a teleport from next to the trigger_teleport with bounds via_mins..via_maxs.
- a cap: an unfinished run reads at most PROGRESS_CAP (99%) of a stage; past the end of a
  course line, a position counts only within END_REACH units of its last point; and
  progress reports zone_distance, the run's closest approach to an end zone (for an
  extra zone, to its trigger), which breaks ties between unfinished runs.
The toolkit refuses a task with a scoring version it does not know.

As a command line (prints JSON), from the RJBench folder:

    python -m uv run harness/tas.py --task tasks/jump_beef_gap1.json info
    python -m uv run harness/tas.py --task tasks/jump_beef_gap1.json simulate run.txt

Inputs are lists of ticks: (buttons, forwardmove, sidemove, upmove, pitch, yaw), one
per server tick (66.67 per second). `rjb.make_tick` builds one. A run's time is the
number of inputs applied before the bot's origin is first inside the finish volume.

The tools give perception and evaluation only. Searching is left to the caller.
"""

import argparse
import json
import math
import shutil
import sys
import time
from pathlib import Path

import numpy as np

import mapgeo
import rjb

HULLS = {"stand": mapgeo.HULL_STAND, "duck": mapgeo.HULL_DUCK, "point": None, None: None}
FINISH_COLOR = (60, 190, 255)
EXTRA_FINISH_COLOR = (170, 120, 255)    # extra end zones (completion scoring)
_MAPS = {}              # map geometry by .bsp path and scoring version, loaded once per process
COURSE_REACH = 1000.0   # a position counts towards progress only this close to the course line
GATE = 0.9              # the next course segment opens once this much of the current one is covered
SCORING_VERSIONS = (None, "completion")     # None: the speedrun rules, for task files without "scoring"
COMPLETION_STAGE_KEYS = ("course_alternatives", "extra_end_zones")     # stage fields of completion scoring only
# Completion scoring:
PROGRESS_CAP = 0.99     # an unfinished run reads at most this fraction of a stage
END_REACH = 128.0       # past a course line's end, a position counts only this close to its last point
GATE_COMPLETION = 0.9
TELEPORT_STEP = 300.0   # a step between two ticks at least this long (and twice the speed) is a teleport
VIA_SLACK = 16.0        # an extra zone's teleport starts this close to its trigger, plus one tick's travel


class TimeUp(RuntimeError):
    """The task's time limit has passed; no more simulations or submissions."""


class CourseLine:
    """Progress along one course line (a list of points), fed one position at a time.

    A position counts within `reach` units of the line. The next segment opens once `gate`
    of the current one is covered. With `end_reach`, a position past the line's last point
    counts only within that many units of it.
    """

    def __init__(self, points, reach=COURSE_REACH, gate=GATE, end_reach=None):
        self.segments = []
        offset = 0.0
        for a, b in zip(points, points[1:]):
            d = [b[k] - a[k] for k in range(3)]
            length = math.sqrt(sum(v * v for v in d))
            self.segments.append((a, d, length, offset))
            offset += length
        self.total = offset
        self.reach, self.end_reach = reach, end_reach
        self._slack = round(1.0 - gate, 9)      # the share of a segment left when the next opens
        self.reset()

    def reset(self):
        self.best, self.current = 0.0, 0

    def update(self, p):
        last = len(self.segments) - 1
        for j in (self.current, self.current + 1):
            if j > last:
                break
            a, d, length, start = self.segments[j]
            t = sum((p[k] - a[k]) * d[k] for k in range(3)) / (length * length)
            if j > self.current and (t <= 0.0
                                     or self.best < start - self._slack * self.segments[self.current][2]):
                # The next segment counts only once the bot is past the checkpoint that
                # starts it and has covered `gate` of the current segment. Without this,
                # standing under a later part of a course that doubles back above
                # itself was credited as having reached that part.
                continue
            past_end = j == last and t > 1.0
            t = min(1.0, max(0.0, t))
            off = math.sqrt(sum((p[k] - a[k] - t * d[k]) ** 2 for k in range(3)))
            if past_end and self.end_reach is not None and off > self.end_reach:
                continue
            along = start + t * length
            if off <= self.reach and along > self.best:
                self.best, self.current = along, j
        return self.best


def inside_box(pos, mins, maxs):
    return all(mins[a] <= pos[a] <= maxs[a] for a in range(3))


def box_distance(pos, mins, maxs):
    """Distance from a point to a box (0 inside it)."""
    return math.sqrt(sum(max(mins[a] - pos[a], 0.0, pos[a] - maxs[a]) ** 2 for a in range(3)))


def via_box(zone):
    """The origins at which a standing player's hull touches an extra end zone's trigger."""
    lo, hi = mapgeo.HULL_STAND
    return ([zone["via_mins"][a] - hi[a] for a in range(3)],
            [zone["via_maxs"][a] - lo[a] for a in range(3)])


def teleported_via(zone, prev, cur):
    """Is the step from state `prev` to the next state `cur` a teleport by the zone's trigger?

    The step is a teleport when it is longer than TELEPORT_STEP and than twice the distance
    prev's velocity covers in a tick, and it starts within that tick's travel plus VIA_SLACK
    of the origins at which the hull touches the trigger. It reads only logged positions and
    velocities, so it needs no map geometry.
    """
    travel = math.sqrt(sum(v * v for v in prev["vel"])) / rjb.TICK_RATE
    step = math.dist(prev["pos"], cur["pos"])
    return (step > max(TELEPORT_STEP, 2.0 * travel)
            and box_distance(prev["pos"], *via_box(zone)) <= travel + VIA_SLACK)


def zone_hit(stage, prev, cur):
    """The end zone of a stage that state `cur` counts in, given the state before it, or None.

    "end" is the stage's end zone (end_mins, end_maxs), which counts whenever the origin is
    inside it. "extra:k" is the stage's k-th extra end zone (completion scoring), which counts only
    when the bot arrives in it by a teleport from next to that zone's trigger (see
    `teleported_via`); `prev` is None for a run's first state.
    """
    pos = cur["pos"]
    if inside_box(pos, stage["end_mins"], stage["end_maxs"]):
        return "end"
    if prev is not None:
        for k, zone in enumerate(stage.get("extra_end_zones", ())):
            if inside_box(pos, zone["end_mins"], zone["end_maxs"]) and teleported_via(zone, prev, cur):
                return f"extra:{k}"
    return None


def zone_distance(stage, pos):
    """Distance from a position to the nearest end zone of a stage; for an extra end zone, to
    the origins at which the hull touches its trigger."""
    return min([box_distance(pos, stage["end_mins"], stage["end_maxs"])]
               + [box_distance(pos, *via_box(zone)) for zone in stage.get("extra_end_zones", ())])


def check_scoring(task, where="task"):
    """Raise ValueError when a task's scoring version is unknown, or its fields do not fit it."""
    scoring = task.get("scoring")
    if scoring not in SCORING_VERSIONS:
        raise ValueError(f"{where} has scoring version {scoring!r}, which this toolkit does not know "
                         f"(it knows {', '.join(v for v in SCORING_VERSIONS if v)} and the speedrun "
                         "rules of task files without one): use the harness the task was built for")
    for key in COMPLETION_STAGE_KEYS:
        if key in task:
            raise ValueError(f"{where}: {key} goes in a stage")
    stages = task.get("stages") or []
    if scoring == "completion" and not stages:
        raise ValueError(f"{where}: completion scoring needs stages")
    for stage in stages:
        name = f"{where}, stage {stage.get('name')}"
        if scoring != "completion":
            if any(key in stage for key in COMPLETION_STAGE_KEYS):
                raise ValueError(f"{name}: course_alternatives and extra_end_zones need completion scoring")
            continue
        check_stage_completion(stage, name)


def check_stage_completion(stage, where):
    """Raise ValueError unless a stage's course_alternatives and extra_end_zones are well formed."""
    for key in COMPLETION_STAGE_KEYS:
        if key in stage and not (isinstance(stage[key], list)
                                 and all(isinstance(entry, dict) for entry in stage[key])):
            raise ValueError(f"{where}: {key} needs a list of objects")
    for k, alt in enumerate(stage.get("course_alternatives", [])):
        check_line(alt.get("course"), f"{where}, course_alternatives[{k}]")
        if not _is_number(alt.get("reach")) or alt["reach"] <= 0:
            raise ValueError(f"{where}, course_alternatives[{k}]: needs a positive reach")
    for k, zone in enumerate(stage.get("extra_end_zones", [])):
        for lo, hi in (("end_mins", "end_maxs"), ("via_mins", "via_maxs")):
            box = (zone.get(lo), zone.get(hi))
            if not all(_is_point(v) for v in box) or any(box[0][a] > box[1][a] for a in range(3)):
                raise ValueError(f"{where}, extra_end_zones[{k}]: needs {lo} and {hi}, three numbers "
                                 "each, with mins at most maxs on every axis")
        description = zone.get("description")
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"{where}, extra_end_zones[{k}]: needs a description")


def check_line(points, where):
    """Raise ValueError unless a course line has two or more points of three numbers each and no
    zero-length segment."""
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError(f"{where}: a course line needs at least two points")
    if not all(_is_point(p) for p in points):
        raise ValueError(f"{where}: every point of a course line needs three numbers")
    if any(math.dist(a, b) < 1e-6 for a, b in zip(points, points[1:])):
        raise ValueError(f"{where}: the course line has a zero-length segment")


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_point(value):
    return isinstance(value, list) and len(value) == 3 and all(_is_number(v) for v in value)


class Toolkit:
    def __init__(self, task_path, timescale=1000.0):
        self.task_path = Path(task_path)
        self.task = rjb.load_task(task_path)
        check_scoring(self.task, str(task_path))
        self.scoring = self.task.get("scoring")
        if self.scoring == "completion":
            for stage in self.task["stages"]:
                check_line(stage["course"], f"{task_path}, stage {stage['name']}")
        self.name = self.task.get("name", self.task_path.stem)
        if self.task.get("run"):
            # A task file with a "run" id gets its own results, ledger and clock, so
            # several runs of one task can go on at the same time.
            self.name = f"{self.name}__{self.task['run']}"
        self.timescale = timescale
        self.dir = rjb.RESULTS / "toolkit" / self.name
        self.dir.mkdir(parents=True, exist_ok=True)
        self._ledger_path = self.dir / "ledger.json"
        self._runs_path = self.dir / "runs.jsonl"
        self._images = len(list(self.dir.glob("*.png")))   # never overwrite earlier images
        self.course = [list(map(float, p)) for p in self._course_points()]
        if self.task.get("stages"):
            self._lines = [self._line(stage["course"]) for stage in self.task["stages"]]
        else:
            self._lines = [CourseLine(self.course)]
        # Each stage's alternative course lines (completion scoring); empty lists otherwise.
        self._alts = [[self._line(alt["course"], alt["reach"]) for alt in stage.get("course_alternatives", [])]
                      for stage in self.task.get("stages") or [{}]]

    def _line(self, points, reach=COURSE_REACH):
        points = [list(map(float, p)) for p in points]
        if self.scoring == "completion":
            return CourseLine(points, reach, gate=GATE_COMPLETION, end_reach=END_REACH)
        return CourseLine(points)

    @property
    def geo(self):
        """The map's geometry, loaded on first use and shared by toolkits on the same map."""
        path = str(rjb.ROOT / self.task["bsp"])
        key = (path, self.scoring)
        if key not in _MAPS:
            _MAPS[key] = mapgeo.for_task(path, self.task)
        return _MAPS[key]

    # -- bookkeeping --------------------------------------------------------

    def usage(self):
        if self._ledger_path.exists():
            return json.loads(self._ledger_path.read_text())
        return {"simulated_ticks": 0, "simulated_runs": 0, "server_launches": 0, "submissions": 0,
                "best_official_ticks": None, "best_official_progress": None,
                "started_at": None, "time_limit_s": None, "plateau_s": None}

    def reset(self, time_limit=None, plateau=None, started_at=None):
        """Archive this task's toolkit folder and start a new ledger and clock.

        `started_at` (a time.time() value, default now) lets several tasks share one clock.

        `plateau` is the trial's plateau window in seconds, if it has one: the trial ends
        early when that long passes without a new best full run from the start. The
        toolkit only reports it (see `status`); the trial runner enforces it.
        """
        if any(self.dir.iterdir()):
            shutil.move(str(self.dir), str(self.dir.with_name(f"{self.name}_{int(time.time())}")))
            self.dir.mkdir(parents=True)
        ledger = dict(self.usage(), started_at=started_at or time.time(), time_limit_s=time_limit,
                      plateau_s=plateau)
        self._ledger_path.write_text(json.dumps(ledger, indent=2))
        self._images = 0
        return ledger

    def clock(self):
        """Seconds used and left on the task's time limit (None where no clock is running)."""
        ledger = self.usage()
        if not ledger.get("started_at"):
            return {"elapsed_s": None, "remaining_s": None}
        elapsed = time.time() - ledger["started_at"]
        limit = ledger.get("time_limit_s")
        return {"elapsed_s": round(elapsed, 1),
                "remaining_s": None if limit is None else round(limit - elapsed, 1)}

    def _check_time(self):
        remaining = self.clock()["remaining_s"]
        if remaining is not None and remaining <= 0:
            raise TimeUp("the trial has ended: its time limit has passed, so simulate and submit "
                         "are closed; reply with your report")

    def _record(self, kind, entries):
        clock = self.clock()
        with open(self._runs_path, "a") as f:
            for entry in entries:
                f.write(json.dumps(dict(entry, kind=kind, time=time.time(),
                                        elapsed_s=clock["elapsed_s"])) + "\n")

    def _log_tool(self, tool):
        """Note a perception-tool call in tools.jsonl (simulations go in runs.jsonl)."""
        try:
            with open(self.dir / "tools.jsonl", "a") as f:
                f.write(json.dumps({"tool": tool, "time": time.time(),
                                    "elapsed_s": self.clock()["elapsed_s"]}) + chr(10))
        except OSError:
            pass

    # -- course progress ----------------------------------------------------

    def _course_points(self):
        if self.task.get("stages"):
            return [p for stage in self.task["stages"] for p in stage["course"]]
        if "course" in self.task:
            return self.task["course"]
        points = [self.task["start_pos"]]
        if "finish_mins" in self.task:
            points.append([(a + b) / 2 for a, b in zip(self.task["finish_mins"],
                                                       self.task["finish_maxs"])])
        return points

    def score(self, states, finished=False):
        """Finish, time and course progress of a run, from its per-tick states.

        A task with one course takes `finished` from the server's finish volume. A
        task with "stages" (several courses played in order, each ending in its own
        zone) is judged here: a stage is complete on the first tick the bot is inside
        its end zone, only the current stage's course line earns progress, and the run
        finishes when the last stage's end zone is entered. `ticks` is then the number
        of inputs applied before that tick.

        Progress: each position is projected onto the course segment the run has
        reached or the one after it, and counts only within COURSE_REACH units of that
        segment. The next segment opens once 90% of the current one is covered. The
        result is the furthest point reached, so falling back later does not lower it.

        Completion scoring (see the module docstring): a stage is also complete on the first tick
        `zone_hit` accepts one of its extra end zones. Its progress is the best fraction
        over its course line and course alternatives, at most PROGRESS_CAP while it is
        unfinished, and counts in units of its own course line, so course_units over
        course_total is course_fraction. The next segment opens once GATE_COMPLETION of the
        current one is covered. Progress adds zone_distance (the closest approach to an
        end zone of the stage the run ends in, 0 for a finished run), course_line (when the
        stage has alternatives: 0 for its course line, k for course_alternatives[k - 1])
        and, for a finished run, end_zone ("end" or "extra:k", as `zone_hit` names them).
        """
        if self.scoring == "completion":
            return self._score_completion(states)
        total = sum(line.total for line in self._lines)
        stages = self.task.get("stages")
        if not stages:
            line = self._lines[0]
            line.reset()
            if finished or not line.segments:
                units = total if finished else 0.0
            else:
                for state in states:
                    line.update(state["pos"])
                units = line.best
            fraction = round(units / total, 4) if total else 0.0
            return {"finished": bool(finished), "ticks": None,
                    "progress": {"course_units": round(units, 1), "course_fraction": fraction,
                                 "course_total": round(total, 1)}}
        k, done, units, ticks = 0, 0.0, 0.0, None
        line = self._lines[0]
        line.reset()
        for i, state in enumerate(states):
            pos = state["pos"]
            stage = stages[k]
            if all(stage["end_mins"][a] <= pos[a] <= stage["end_maxs"][a] for a in range(3)):
                done += line.total
                units = done
                k += 1
                if k == len(stages):
                    ticks = i
                    break
                line = self._lines[k]
                line.reset()
                continue
            units = max(units, done + line.update(pos))
        return {"finished": ticks is not None, "ticks": ticks,
                "progress": {"course_units": round(units, 1),
                             "course_fraction": round(units / total, 4),
                             "course_total": round(total, 1),
                             "stages_done": k,
                             "stage": stages[min(k, len(stages) - 1)]["name"]}}

    def _stage_lines(self, k):
        """Stage k's course line and its alternatives, reset for a new run of the stage."""
        lines = [self._lines[k]] + self._alts[k]
        for line in lines:
            line.reset()
        return lines

    def _score_completion(self, states):
        stages = self.task["stages"]
        total = sum(line.total for line in self._lines)
        k, done, units, ticks, end_zone, prev = 0, 0.0, 0.0, None, None, None
        nearest, best, best_line = math.inf, 0.0, 0
        lines = self._stage_lines(0)
        for i, state in enumerate(states):
            pos = state["pos"]
            stage = stages[k]
            hit = zone_hit(stage, prev, state)
            prev = state
            if hit is not None:
                done += self._lines[k].total
                units = done
                k += 1
                if k == len(stages):
                    ticks, end_zone = i, hit
                    break
                lines = self._stage_lines(k)
                nearest, best, best_line = math.inf, 0.0, 0
                continue
            nearest = min(nearest, zone_distance(stage, pos))
            fractions = [line.update(pos) / line.total for line in lines]
            fraction = max(fractions)
            if fraction > best:
                best, best_line = fraction, fractions.index(fraction)
            units = max(units, done + min(fraction, PROGRESS_CAP) * self._lines[k].total)
        finished = ticks is not None
        last = min(k, len(stages) - 1)
        if not finished and nearest == math.inf and states:
            nearest = zone_distance(stages[last], states[-1]["pos"])
        progress = {"course_units": round(units, 1), "course_fraction": round(units / total, 4),
                    "course_total": round(total, 1), "stages_done": k, "stage": stages[last]["name"],
                    "zone_distance": 0.0 if finished else (round(nearest, 1) if states else None)}
        if finished:
            progress["end_zone"] = end_zone
        elif self._alts[last]:
            progress["course_line"] = best_line
        return {"finished": finished, "ticks": ticks, "progress": progress}

    def max_unfinished_units(self):
        """The most course_units an unfinished run can read (under completion scoring, below the cap)."""
        total = sum(line.total for line in self._lines)
        if self.scoring == "completion":
            return total - (1.0 - PROGRESS_CAP) * self._lines[-1].total
        return total

    def capped_fraction(self, units):
        """course_fraction for an unfinished run's course_units, clamped to what scoring allows."""
        total = sum(line.total for line in self._lines)
        if not total:
            return 0.0
        if self.scoring == "completion":
            units = min(units, self.max_unfinished_units())
        return round(units / total, 4)

    def progress(self, states, finished=False):
        """How far along the course a run got; see `score`."""
        return self.score(states, finished)["progress"]

    def _charge(self, **changes):
        ledger = self.usage()
        for key, amount in changes.items():
            ledger[key] = ledger.get(key, 0) + amount
        self._ledger_path.write_text(json.dumps(ledger, indent=2))
        return ledger

    def _finish_boxes(self):
        """(mins, maxs, colour) of every box that completes a stage, for the renders."""
        boxes = self._primary_boxes()
        for stage in self.task.get("stages") or []:
            boxes += [(zone["end_mins"], zone["end_maxs"], EXTRA_FINISH_COLOR)
                      for zone in stage.get("extra_end_zones", [])]
        return boxes

    def _primary_boxes(self):
        """(mins, maxs, colour) of the finish volume or each stage's end zone."""
        if self.task.get("stages"):
            return [(stage["end_mins"], stage["end_maxs"], FINISH_COLOR)
                    for stage in self.task["stages"]]
        if "finish_mins" not in self.task:
            return []
        return [(self.task["finish_mins"], self.task["finish_maxs"], FINISH_COLOR)]

    def _image_path(self, kind):
        self._images += 1
        return self.dir / f"{kind}_{self._images:03d}.png"

    # -- information --------------------------------------------------------

    def best_full_run(self):
        """The best full run from the start so far, simulated or validly submitted, or None.

        Probes from other starting states are left out, since their progress is not
        comparable. Under completion scoring, of unfinished runs with the same course_units the
        one with the smaller zone_distance is better. Of runs that tie, the first one
        counts, so `time` is when the best was set.
        """
        best = None
        if self._runs_path.exists():
            for line in open(self._runs_path):
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                kind = entry.get("kind")
                if not (kind == "simulate" or (kind == "submit" and entry.get("valid"))):
                    continue
                finished = bool(entry.get("finished")) and entry.get("ticks") is not None
                key = (1, -entry["ticks"]) if finished else (0, entry.get("course_units") or 0.0)
                if not finished and self.scoring == "completion":
                    # Capped runs tie on course_units; the one closer to an end zone ranks higher.
                    distance = entry.get("zone_distance")
                    key += (-(math.inf if distance is None else distance),)
                if best is None or key > best[0]:
                    best = (key, dict(finished=finished, ticks=entry.get("ticks") if finished else None,
                                      course_units=entry.get("course_units"), kind=kind,
                                      time=entry.get("time")))
                    if "zone_distance" in entry:
                        best[1]["zone_distance"] = entry["zone_distance"]
        return best and best[1]

    def status(self):
        """Time left, best official result, best full run and plateau window left.

        Unfinished results give their place on the course line (and, for staged tasks,
        the stage they reached; under completion scoring, their zone_distance as well).
        `best_full_run.seconds_ago` is how long ago it was set.
        """
        ledger, now = self.usage(), time.time()
        ends, acc = [], 0.0
        for line in self._lines:
            acc += line.total
            ends.append(acc)

        def place(units, distance=None):
            if self.scoring == "completion":
                units = min(units, round(self.max_unfinished_units(), 1))
            out = {"finished": False, "course_units": units, "course_fraction": self.capped_fraction(units)}
            if self.task.get("stages"):
                out["stages_done"] = sum(1 for end in ends if end <= units + 1e-6)
                out["stages"] = len(ends)
            if self.scoring == "completion":
                out["zone_distance"] = distance
            return out

        official = None
        if ledger.get("best_official_ticks") is not None:
            official = {"finished": True, "ticks": ledger["best_official_ticks"]}
        elif ledger.get("best_official_progress") is not None:
            official = place(ledger["best_official_progress"], ledger.get("best_official_zone_distance"))
        best = self.best_full_run()
        full = None
        if best:
            full = ({"finished": True, "ticks": best["ticks"]} if best["finished"]
                    else place(best["course_units"] or 0.0, best.get("zone_distance")))
            full["seconds_ago"] = round(now - best["time"], 1)
        plateau = None
        if ledger.get("plateau_s") and ledger.get("started_at"):
            since = best["time"] if best else ledger["started_at"]
            plateau = {"window_s": ledger["plateau_s"],
                       "left_s": round(ledger["plateau_s"] - (now - since), 1)}
        return {"clock": self.clock(), "best_official": official, "best_full_run": full,
                "plateau": plateau}

    def task_info(self):
        self._log_tool("task_info")
        status = self.status()
        info = {
            "name": self.name,
            "map": self.task["map"],
            "description": self.task.get("description", ""),
            "notes": self.task.get("notes", []),
            "class": self.task.get("class", "soldier"),
            "start_pos": self.task["start_pos"],
            "start_ang_pitch_yaw": self.task["start_ang"],
            "finish_mins": self.task.get("finish_mins"),
            "finish_maxs": self.task.get("finish_maxs"),
            "tick_rate": rjb.TICK_RATE,
            "input_format": "buttons forwardmove sidemove upmove pitch yaw, one line per tick",
            "buttons": {"attack": rjb.IN_ATTACK, "jump": rjb.IN_JUMP, "duck": rjb.IN_DUCK,
                        "forward": rjb.IN_FORWARD, "back": rjb.IN_BACK,
                        "moveleft": rjb.IN_MOVELEFT, "moveright": rjb.IN_MOVERIGHT},
            "player_hull_stand": mapgeo.HULL_STAND,
            "player_hull_duck": mapgeo.HULL_DUCK,
            "eye_height": mapgeo.EYE_HEIGHT,
            "course": self.course,
            "stages": [{"name": stage["name"], "description": stage.get("description", ""),
                        "course": stage["course"], "end_mins": stage["end_mins"],
                        "end_maxs": stage["end_maxs"]}
                       for stage in self.task.get("stages", [])] or None,
            "ranking": "finished runs by ticks (fewer is better); unfinished runs rank below "
                       "all finished ones, by course progress (more is better)",
            "geometry": self.geo.summary(),
            "usage": self.usage(),
            "clock": status["clock"],
            "best_full_run": status["best_full_run"],
            "plateau": status["plateau"],
        }
        return self._task_info_completion(info) if self.scoring == "completion" else info

    def _task_info_completion(self, info):
        """task_info under completion scoring: stages with their alternatives and extra end zones."""
        stages = []
        for stage in self.task["stages"]:
            entry = {"name": stage["name"], "description": stage.get("description", ""),
                     "course": stage["course"], "end_mins": stage["end_mins"], "end_maxs": stage["end_maxs"]}
            if stage.get("course_alternatives"):
                entry["course_alternatives"] = [{"course": alt["course"], "reach": alt["reach"]}
                                                for alt in stage["course_alternatives"]]
            if stage.get("extra_end_zones"):
                entry["extra_end_zones"] = [
                    {key: zone[key] for key in ("end_mins", "end_maxs", "via_mins", "via_maxs", "description")
                     if key in zone}
                    for zone in stage["extra_end_zones"]]
            stages.append(entry)
        info["stages"] = stages
        info["scoring"] = self.scoring
        info["ranking"] = (
            "finished runs by ticks (fewer is better); unfinished runs rank below all finished ones, by "
            "course progress (more is better). A stage is complete on the first tick the bot's origin is "
            "inside its end zone (end_mins, end_maxs), or inside one of its extra_end_zones on a tick it "
            "arrives there by a teleport from next to that zone's trigger (via_mins, via_maxs). Progress "
            "in a stage is the best fraction over its course line and its course_alternatives, counted "
            f"in units of its course line; past the end of a line, a position counts only within "
            f"{END_REACH:g} units of its last point; an unfinished run reads at most "
            f"{100 * PROGRESS_CAP:g}% of a stage. zone_distance is the run's closest approach to one of "
            "the stage's end zones (for an extra end zone, to the origins at which the hull touches its "
            "trigger); of unfinished runs with the same progress, the one with the smaller zone_distance "
            "ranks higher.")
        return info

    def map_entities(self):
        """Respawn points and non-solid volumes with bounds: teleports, regen zones, hurt and push
        triggers, catapults (with their speed and the origin of their launch target), gravity zones
        (with their gravity) and water. See mapgeo.MapGeometry.volumes for the fields."""
        self._log_tool("map_entities")
        return {
            "hints": self._hints(),
            "points": self.geo.point_entities({"info_teleport_destination", "info_player_teamspawn"}),
            "volumes": self.geo.volumes({"trigger_teleport", "func_regenerate", "trigger_hurt",
                                         "trigger_push", "func_nogrenades", "trigger_catapult",
                                         "trigger_gravity", "water"}),
        }

    def _hints(self):
        """The map's own on-screen help texts, with the place where each one is shown.

        A player sees these in the game on walking up to a jump, so the toolkit passes
        them on: [{"at": [x, y, z], "text": "..."}].
        """
        texts = {}
        for entity in self.geo.entities:
            if entity.get("classname") == "game_text" and entity.get("targetname"):
                texts[entity["targetname"]] = entity.get("message", "")
        hints = []
        for entity in self.geo.entities:
            output = entity.get("OnStartTouch", "")
            if entity.get("classname") != "trigger_multiple" or ",Display" not in output:
                continue
            name = output.split(",")[0]
            parts = [texts[key] for key in (name, name + "a", name + "b") if key in texts]
            if parts:
                hints.append({"at": [float(v) for v in entity.get("origin", "0 0 0").split()],
                              "text": " ".join(parts)})
        return hints

    def trace(self, start, end, hull="point"):
        """Sweep a point or a player hull ("stand", "duck") through the map's solid geometry."""
        self._log_tool("trace")
        return self.geo.trace(start, end, HULLS[hull])

    def ground_below(self, position, hull="stand"):
        self._log_tool("ground_below")
        return self.geo.ground_below(position, HULLS[hull])

    # -- images -------------------------------------------------------------

    def render(self, position, angles, fov=90.0, path_points=None, size=(960, 540)):
        """Perspective view from a player position (feet) and [pitch, yaw]. Returns a PNG path."""
        self._log_tool("render")
        image = self.geo.render(position, angles, fov=fov, size=size,
                                extra_boxes=self._finish_boxes(), path_points=path_points)
        path = self._image_path("view")
        image.save(path)
        return str(path)

    def render_top(self, center, span, ceiling=None, path_points=None, size=(1000, 700)):
        self._log_tool("render_top")
        image = self.geo.render_top(center, span, size=size, ceiling=ceiling,
                                    extra_boxes=self._finish_boxes(), path_points=path_points)
        path = self._image_path("top")
        image.save(path)
        return str(path)

    def render_section(self, axis, value, center, span, path_points=None, size=(1000, 500)):
        self._log_tool("render_section")
        image = self.geo.render_section(axis, value, center, span, size=size,
                                        extra_boxes=self._finish_boxes(), path_points=path_points)
        path = self._image_path("section")
        image.save(path)
        return str(path)

    def plot_run(self, result, margin=200.0):
        """Draw a simulated run over a cross-section and a top view. Returns PNG paths."""
        self._log_tool("plot_run")
        points = np.array([s["pos"] for s in result["states"]])
        lo, hi = points.min(axis=0), points.max(axis=0)
        for mins, maxs, _ in self._primary_boxes():
            # Include the near part of the finish volume so the target is in frame.
            lo = np.minimum(lo, np.clip(lo, mins, maxs))
            hi = np.maximum(hi, np.clip(hi, mins, maxs))
        center = (lo + hi) / 2
        extent = hi - lo
        # Section along whichever horizontal axis the run mostly travels.
        along = 0 if extent[0] >= extent[1] else 1
        axis = "y" if along == 0 else "x"
        span = max(extent[along], extent[2] * 2.0, 400.0) + 2 * margin
        section = self.render_section(axis, float(np.median(points[:, 1 - along])), center, span,
                                      path_points=points)
        top_span = max(extent[0], extent[1] * 1.4, 400.0) + 2 * margin
        top = self.render_top(center, top_span, ceiling=float(hi[2] + 200.0), path_points=points)
        return {"section": section, "top": top}

    # -- simulation ---------------------------------------------------------

    def _task_for(self, start):
        task = dict(self.task)
        if start:
            task["start_pos"] = start["pos"]
            task["start_ang"] = start.get("ang", self.task["start_ang"])
            task["start_vel"] = start.get("vel", [0, 0, 0])
            task["settle"] = 1
        return task

    def simulate_batch(self, input_sets, start=None, states=True):
        """Run several input sets in one server launch (runs are back to back).

        start: optional {"pos": [x, y, z], "ang": [pitch, yaw], "vel": [x, y, z]} to
        probe from any state instead of the task's start. Ammo and weapon timers are
        fresh in a probe, so it is not an exact resume of a longer run.
        """
        with rjb.server_lock(f"tk_{self.name}"):   # until logs are read and the ledger updated
            return self._simulate_batch(input_sets, start, states)

    def _simulate_batch(self, input_sets, start, states):
        self._check_time()
        out = f"tk_{self.name}"
        results = rjb.evaluate(self._task_for(start), input_sets, mode="session",
                               timescale=self.timescale, out=out, log=True)
        for k, result in enumerate(results):
            result.pop("seconds_for_job", None)
            result.pop("input", None)
            result["probe"] = bool(start)
            run_states = rjb.read_states(rjb.RESULTS / out / f"{out}_t{k:04d}.log")
            score = self.score(run_states, result["finished"])
            if self.task.get("stages"):
                result["finished"], result["ticks"] = score["finished"], score["ticks"]
                if start:
                    # A probe is not judged as a run, but say which end zones it reached.
                    result["finished"], result["ticks"] = False, None
                    result["end_zones_entered"] = self._zones_entered(run_states)
                    if self.scoring == "completion":
                        result["end_zones_entered_by"] = self._zones_entered(run_states, by=True)
            # Progress is measured from the task's start, so it means nothing for a probe.
            result["progress"] = None if start else score["progress"]
            if self.scoring == "completion":
                # The server's finish volume is unused in staged tasks; completion gives zone_distance here.
                result["min_dist"] = None if start else score["progress"]["zone_distance"]
            if states:
                result["states"] = run_states
        self._record("probe" if start else "simulate",
                     [self._run_entry(r["progress"], finished=r["finished"], ticks=r["ticks"], inputs=len(i))
                      for r, i in zip(results, input_sets)])
        self._charge(simulated_ticks=sum(r["ticks_played"] for r in results),
                     simulated_runs=len(results), server_launches=1)
        return results

    def _run_entry(self, progress, **entry):
        """A runs.jsonl entry: the given fields, course_units and, under completion scoring, zone_distance."""
        entry["course_units"] = progress["course_units"] if progress else None
        if self.scoring == "completion":
            entry["zone_distance"] = progress["zone_distance"] if progress else None
        return entry

    def _zones_entered(self, states, by=False):
        """{stage name: first tick inside that stage's end zone}, for probes.

        Under completion scoring a tick counts when `zone_hit` accepts one of the stage's end zones;
        with `by`, the values are the zones' names ("end", "extra:k") in place of the ticks.
        """
        entered = {}
        if self.scoring == "completion":
            for stage in self.task["stages"]:
                for i, state in enumerate(states):
                    hit = zone_hit(stage, states[i - 1] if i else None, state)
                    if hit is not None:
                        entered[stage["name"]] = hit if by else i
                        break
            return entered
        for stage in self.task["stages"]:
            for i, state in enumerate(states):
                pos = state["pos"]
                if all(stage["end_mins"][a] <= pos[a] <= stage["end_maxs"][a] for a in range(3)):
                    entered[stage["name"]] = i
                    break
        return entered

    def simulate(self, inputs, start=None, states=True):
        return self.simulate_batch([inputs], start=start, states=states)[0]

    def submit(self, inputs):
        """Official result: two fresh server launches that must agree tick for tick.

        A run that does not finish is still valid; it is ranked by its course progress.
        """
        with rjb.server_lock(f"tk_{self.name}"):
            return self._submit(inputs)

    def _submit(self, inputs):
        self._check_time()
        out = f"tk_{self.name}_submit"
        runs = rjb.evaluate(self.task, [inputs, inputs], mode="fresh",
                            timescale=self.timescale, out=out, log=True)
        logs = [rjb.load_log(rjb.RESULTS / out / f"{out}_f{k:04d}_t0000.log") for k in range(2)]
        score = self.score(rjb.read_states(rjb.RESULTS / out / f"{out}_f0000_t0000.log"),
                           runs[0]["finished"])
        if self.task.get("stages"):
            for run in runs:    # the logs are compared below, so one score serves both
                run["finished"], run["ticks"] = score["finished"], score["ticks"]
        agree = logs[0] == logs[1] and runs[0]["ticks"] == runs[1]["ticks"]
        valid = agree and all(r["round_ok"] for r in runs)
        finished = valid and runs[0]["finished"]
        progress = score["progress"]
        ledger = self._charge(submissions=1, server_launches=2,
                              simulated_ticks=sum(r["ticks_played"] for r in runs))
        best_ticks = ledger.get("best_official_ticks")
        best_units = ledger.get("best_official_progress")
        if finished:
            better = best_ticks is None or runs[0]["ticks"] < best_ticks
        elif self.scoring == "completion":
            # Capped runs tie on course_units; of those, the one that came closer to an end zone is better.
            distance = progress["zone_distance"]
            key = (progress["course_units"], -(math.inf if distance is None else distance))
            best_distance = ledger.get("best_official_zone_distance")
            better = valid and best_ticks is None and (
                best_units is None or key > (best_units, -(math.inf if best_distance is None else best_distance)))
        else:
            better = valid and best_ticks is None and (best_units is None
                                                       or progress["course_units"] > best_units)
        if better:
            if finished:
                ledger["best_official_ticks"] = runs[0]["ticks"]
                inputs = inputs[:runs[0]["ticks"]]
            ledger["best_official_progress"] = progress["course_units"]
            if self.scoring == "completion":
                ledger["best_official_zone_distance"] = progress["zone_distance"]
            self._ledger_path.write_text(json.dumps(ledger, indent=2))
            rjb.write_input_file(self.dir / "best_official.txt", inputs)
        self._record("submit", [self._run_entry(progress, valid=valid, finished=runs[0]["finished"],
                                                ticks=runs[0]["ticks"], inputs=len(inputs))])
        return {"valid": valid, "replays_agree": agree, "finished": runs[0]["finished"],
                "ticks": runs[0]["ticks"] if finished else None,
                "seconds": runs[0]["ticks"] / rjb.TICK_RATE if finished else None,
                "progress": progress,
                # As in simulate: under completion scoring, min_dist is the progress's zone_distance.
                "min_dist": progress["zone_distance"] if self.scoring == "completion" else runs[0]["min_dist"],
                "is_new_best": better,
                "best_official_ticks": ledger["best_official_ticks"],
                "best_official_progress": ledger["best_official_progress"]}


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------

def floats(text):
    return [float(v) for v in text.replace(",", " ").split()]


def brief(result):
    """A run result without its per-tick states, for printing."""
    return {k: v for k, v in result.items() if k != "states"}


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--task", required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("info")
    sub.add_parser("entities")
    p = sub.add_parser("reset", help="archive this task's results and restart its clock")
    p.add_argument("--time-limit", type=float, help="seconds until simulate and submit close")
    p.add_argument("--plateau", type=float, help="the trial's plateau window in seconds, to report")
    sub.add_parser("status", help="time left, best results and plateau window left")

    p = sub.add_parser("trace")
    p.add_argument("start")
    p.add_argument("end")
    p.add_argument("--hull", default="point", choices=["point", "stand", "duck"])

    p = sub.add_parser("render")
    p.add_argument("position")
    p.add_argument("angles", help='"pitch yaw"')
    p.add_argument("--fov", type=float, default=90.0)

    p = sub.add_parser("top")
    p.add_argument("center")
    p.add_argument("span", type=float)
    p.add_argument("--ceiling", type=float)

    p = sub.add_parser("section")
    p.add_argument("axis", choices=["x", "y", "z"])
    p.add_argument("value", type=float)
    p.add_argument("center")
    p.add_argument("span", type=float)

    p = sub.add_parser("simulate")
    p.add_argument("inputs", nargs="+")
    p.add_argument("--start-pos")
    p.add_argument("--start-ang")
    p.add_argument("--start-vel")
    p.add_argument("--states", help="write the full trajectories to this JSON file")
    p.add_argument("--plot", action="store_true", help="also draw each run over the map")

    p = sub.add_parser("submit")
    p.add_argument("inputs")

    args = parser.parse_args()
    tk = Toolkit(args.task)

    if args.command == "info":
        out = tk.task_info()
    elif args.command == "entities":
        out = tk.map_entities()
    elif args.command == "reset":
        out = tk.reset(args.time_limit, args.plateau)
    elif args.command == "status":
        out = tk.status()
    elif args.command == "trace":
        out = tk.trace(floats(args.start), floats(args.end), args.hull)
    elif args.command == "render":
        out = {"image": tk.render(floats(args.position), floats(args.angles), fov=args.fov)}
    elif args.command == "top":
        out = {"image": tk.render_top(floats(args.center), args.span, ceiling=args.ceiling)}
    elif args.command == "section":
        out = {"image": tk.render_section(args.axis, args.value, floats(args.center), args.span)}
    elif args.command == "simulate":
        start = None
        if args.start_pos:
            start = {"pos": floats(args.start_pos)}
            if args.start_ang:
                start["ang"] = floats(args.start_ang)
            if args.start_vel:
                start["vel"] = floats(args.start_vel)
        results = tk.simulate_batch([rjb.read_input_file(p) for p in args.inputs], start=start)
        if args.states:
            Path(args.states).write_text(json.dumps(results))
        out = []
        for path, result in zip(args.inputs, results):
            entry = dict(brief(result), input=path)
            if args.plot:
                entry["images"] = tk.plot_run(result)
            out.append(entry)
    else:
        out = tk.submit(rjb.read_input_file(args.inputs))
    json.dump(out, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()

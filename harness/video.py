"""Render a run as a video: a chase camera following the bot through the map geometry, or the
bot's own first-person view (`--view first-person`), or a camera planned by
harness/camera_path.py (`--camera-path <file>`).

From the RJBench folder:

    python -m uv run harness/video.py --task tasks/jump_beef_beginner.json \
        --inputs results/toolkit/jump_beef_beginner/best_official.txt \
        --out results/videos/run.mp4 --label "My run"

The inputs are replayed once on a fresh server launch (the same way `submit` runs them)
to get the trajectory; the frames are then drawn offline from the map file. The bot is
the red box, a rocket in flight is the small yellow box, the yellow line is the recent
path, and the translucent blue box is the finish volume (violet boxes are a stage's extra end
zones). A rocket leaves a trail and flashes when fired; an explosion shows as an orange fireball
and a ring that grows to the blast radius.
The overlay gives horizontal and vertical speed and the rockets in the clip, and the keys panel
shows which of W A S D, jump, crouch and fire the bot pressed since the previous frame (a partly
lit key is a move below full speed). The first-person view looks along the bot's view angles from its eye position (68 units up
standing, 45 ducked).
"""

import argparse
import math
import multiprocessing
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import ImageDraw

sys.path.insert(0, str(Path(__file__).resolve().parent))

import mapgeo
import rjb

BOT_COLOR = (225, 70, 60)
ROCKET_COLOR = (255, 205, 40)
FINISH_COLOR = (60, 190, 255)
EXTRA_FINISH_COLOR = (170, 120, 255)    # a stage's extra end zones (completion scoring), as in tas.py
CAMERA_BACK = 340.0
CAMERA_UP = 150.0
TRAIL_TICKS = 200
ROCKET_TRAIL_TICKS = 40
BLAST_TICKS = 18
FLASH_TICKS = 5
BLAST_RADIUS = 146.0      # a rocket's splash radius, units
MUZZLE_FORWARD, MUZZLE_RIGHT = 23.5, 12.0     # where a rocket spawns, from the eye along the aim
MUZZLE_UP = {False: -3.0, True: 8.0}          # standing, ducked
POINT_BLANK = 48.0        # a rocket gone within its first tick exploded within this of the muzzle
ROCKET_SWAP = 100.0       # the logged rocket moving further than this in a tick is another rocket
FULL_MOVE = 240.0         # a soldier's full speed: forwardmove or sidemove this large is a held key
EYE_DUCKED = 45.0
FIRST_PERSON_FOV = 100.0   # horizontal, degrees

_geo = None
_finish = None


def chase_camera(states, geo):
    """A smoothed camera position for every state, behind the bot along its heading."""
    cameras = []
    heading = np.array([-1.0, 0.0])
    camera = None
    previous = None
    for state in states:
        pos = np.array(state["pos"])
        speed = math.hypot(state["vel"][0], state["vel"][1])
        teleported = previous is not None and np.linalg.norm(pos - previous) > 300.0
        if speed > 60.0:
            target = np.array(state["vel"][:2]) / speed
            heading = heading * 0.97 + target * 0.03
            heading /= max(np.linalg.norm(heading), 1e-6)
        focus = pos + np.array([0.0, 0.0, 50.0])
        wanted = focus + np.array([-heading[0] * CAMERA_BACK, -heading[1] * CAMERA_BACK, CAMERA_UP])
        hit = geo.trace(list(focus), list(wanted))
        if hit["fraction"] < 1.0:      # keep the camera on the bot's side of any wall
            wanted = focus + (wanted - focus) * max(hit["fraction"] - 0.08, 0.05)
        if camera is None or teleported:
            camera = wanted
        else:
            camera = camera * 0.85 + wanted * 0.15
        cameras.append(camera.copy())
        previous = pos
    return cameras


def _init(bsp, task, finish):
    global _geo, _finish
    _geo = mapgeo.for_task(bsp, task)
    _finish = finish


def _project(p, camera, right, up, forward, focal, size):
    c = (np.array(p) - camera) @ np.stack([right, up, forward]).T
    if c[2] <= 4.0:
        return None
    return size[0] / 2 + focal * c[0] / c[2], size[1] / 2 - focal * c[1] / c[2], c[2]


def _effects(image, depth, fx, camera, right, up, forward, focal, size):
    """Rocket trails, firing flashes and explosions, drawn over the scene with soft alpha.

    An explosion is a fireball that fades quickly and a thin shockwave ring that grows to the
    rocket's blast radius. Screen sizes are capped so a blast at the camera does not hide the view.
    """
    from PIL import Image
    layer = Image.new("RGBA", size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    cap = 0.16 * size[1]
    for seg in fx["trails"]:
        pts = [_project(p, camera, right, up, forward, focal, size) for p in seg]
        for k in range(1, len(pts)):
            a, b = pts[k - 1], pts[k]
            if a and b:
                fade = k / len(pts)
                width = max(2, int(2 + 3 * fade))
                draw.line([a[:2], b[:2]], fill=(30, 30, 35, int(40 + 100 * fade)), width=width + 2)
                draw.line([a[:2], b[:2]], fill=(255, 225, 170, int(60 + 180 * fade)), width=width)
    for p, age, kind in fx["bursts"]:
        q = _project(p, camera, right, up, forward, focal, size)
        if q is None:
            continue
        x, y, z = q
        ix, iy = int(min(max(x, 0), size[0] - 1)), int(min(max(y, 0), size[1] - 1))
        hidden = 0.3 if depth[iy, ix] < z - 40.0 else 1.0       # behind a wall: show faintly
        if kind == "blast":
            life = age / BLAST_TICKS
            core = min(focal * (20.0 + 25.0 * life) / z, cap)
            alpha = hidden * max(0.0, 1.0 - 2.0 * life)
            if alpha > 0:
                draw.ellipse([x - core, y - core, x + core, y + core], fill=(255, 130, 30, int(170 * alpha)))
                c = core * 0.5
                draw.ellipse([x - c, y - c, x + c, y + c], fill=(255, 235, 150, int(220 * alpha)))
            ring = focal * (30.0 + (BLAST_RADIUS - 30.0) * math.sqrt(life)) / z
            draw.ellipse([x - ring, y - ring, x + ring, y + ring], outline=(255, 160, 60, int(230 * hidden * (1.0 - life))),
                         width=3)
        else:
            life = age / FLASH_TICKS
            r = min(focal * (5.0 + 4.0 * life) / z, 0.06 * size[1])
            alpha = hidden * (1.0 - life)
            draw.ellipse([x - r, y - r, x + r, y + r], fill=(255, 245, 200, int(220 * alpha)))
    return Image.alpha_composite(image.convert("RGBA"), layer).convert("RGB")


def _keys(draw, keys, size):
    """A keys panel in the bottom-left corner: W A S D, then jump, crouch and fire."""
    unit, gap = 22, 3
    x0, y0 = 10, size[1] - 3 * (unit + gap) - 8
    def key(x, y, w, label, level):
        fill = (int(40 + 200 * level), int(40 + 200 * level), int(45 + 195 * level))
        draw.rounded_rectangle([x, y, x + w, y + unit], radius=4, fill=fill, outline=(200, 200, 205))
        tw = draw.textlength(label)
        draw.text((x + (w - tw) / 2, y + 5), label, fill=(15, 15, 15) if level > 0.5 else (220, 220, 220))
    step = unit + gap
    key(x0 + step, y0, unit, "W", keys["w"])
    key(x0, y0 + step, unit, "A", keys["a"])
    key(x0 + step, y0 + step, unit, "S", keys["s"])
    key(x0 + 2 * step, y0 + step, unit, "D", keys["d"])
    key(x0, y0 + 2 * step, 3 * unit + 2 * gap, "jump", keys["jump"])
    key(x0 + 3 * step + 6, y0 + step, 2 * unit, "duck", keys["duck"])
    key(x0 + 3 * step + 6, y0 + 2 * step, 2 * unit, "fire", keys["fire"])


def _frame(job):
    """One frame, as raw RGB bytes."""
    pos, camera, rocket, trail, lines, size, view, fx = job
    pos = np.array(pos)
    camera = np.array(camera)
    if view is None:
        focus = pos + np.array([0.0, 0.0, 50.0])
        look = focus - camera
        look /= np.linalg.norm(look)
        pitch = -math.degrees(math.asin(max(-1.0, min(1.0, look[2]))))
        yaw = math.degrees(math.atan2(look[1], look[0]))
        fov = 90.0
    else:
        pitch, yaw, fov, draw_bot = view
    forward, right, up = mapgeo.angle_vectors(pitch, yaw)
    focal = (size[0] / 2) / math.tan(math.radians(fov) / 2)

    items = _geo._draw_list(_finish)
    boxes = []
    if view is None or view[3]:      # the bot itself is not drawn from its own eyes
        boxes.append((pos + np.array(mapgeo.HULL_STAND[0]), pos + np.array(mapgeo.HULL_STAND[1]), BOT_COLOR))
    if rocket is not None:
        rocket = np.array(rocket)
        half = 10.0 if view is None or view[3] else 4.0     # small from the eyes, where it starts close
        boxes.append((rocket - half, rocket + half, ROCKET_COLOR))
    for mins, maxs, color in boxes:
        for normal, poly in mapgeo.box_polygons(list(mins), list(maxs)):
            items.append((poly, normal, color, 1.0))
    image, depth = _geo._rasterize(items, camera, right, up, forward, size, focal=focal)
    if fx:
        image = _effects(image, depth, fx, camera, right, up, forward, focal, size)

    draw = ImageDraw.Draw(image)
    if len(trail) > 1:
        cam = (np.array(trail) - camera) @ np.stack([right, up, forward]).T
        points = [(size[0] / 2 + focal * c[0] / c[2], size[1] / 2 - focal * c[1] / c[2])
                  if c[2] > 4 else None for c in cam]
        for a, b in zip(points, points[1:]):
            if a and b:
                draw.line([a, b], fill=(255, 235, 60), width=2)
    if view is not None and not view[3]:
        cx, cy = size[0] / 2, size[1] / 2
        for a, b in (((cx - 7, cy), (cx - 2, cy)), ((cx + 2, cy), (cx + 7, cy)),
                     ((cx, cy - 7), (cx, cy - 2)), ((cx, cy + 2), (cx, cy + 7))):
            draw.line([a, b], fill=(255, 255, 255), width=1)
    for k, line in enumerate(lines):          # white with a dark outline, readable on any geometry
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if dx or dy:
                    draw.text((8 + dx, 6 + 13 * k + dy), line, fill=(0, 0, 0))
        draw.text((8, 6 + 13 * k), line, fill=(255, 255, 255))
    if fx and fx.get("keys") is not None:
        _keys(draw, fx["keys"], size)
    return image.tobytes()


def _eye(state):
    return np.array(state["pos"]) + np.array([0.0, 0.0, EYE_DUCKED if state.get("ducked") else mapgeo.EYE_HEIGHT])


def _rocket_events(states, geometry):
    """(state index, position, "flash" or "blast") for every shot and explosion.

    The state log has the oldest rocket in flight. Every shot flashes at the muzzle. A rocket
    explodes where it was last seen when it is gone from the log. A rocket that never shows in the
    log hit a surface on its first tick: it explodes where its line of flight meets the map.
    """
    events = []
    for i in range(1, len(states)):
        a, b = states[i - 1], states[i]
        seen_a = a["rocket"] if a["rockets_in_flight"] else None
        seen_b = b["rocket"] if b["rockets_in_flight"] else None
        gone = seen_a is not None and (seen_b is None or math.dist(seen_a, seen_b) > ROCKET_SWAP)
        if gone:
            events.append((i, seen_a, "blast"))
        if not (b["clip"] < a["clip"] or b["rockets_in_flight"] > a["rockets_in_flight"]):
            continue
        forward, right, up = mapgeo.angle_vectors(b["pitch"], b["yaw"])
        eye = _eye(b)
        muzzle = eye + forward * MUZZLE_FORWARD + right * MUZZLE_RIGHT + up * MUZZLE_UP[bool(b.get("ducked"))]
        events.append((i, muzzle.tolist(), "flash"))
        if b["rockets_in_flight"] - a["rockets_in_flight"] < 1 - int(gone):
            hit = geometry().trace(eye, muzzle + forward * POINT_BLANK)
            events.append((i, hit["end"], "blast"))
    return events


def render_video(task, states, out_path, label="", step=2, size=(640, 360), workers=None,
                 hold_seconds=1.5, view="chase", camera_path=None, inputs=None, effects=True):
    """Write an mp4 of a trajectory (a list of per-tick states from rjb.read_states)."""
    import imageio_ffmpeg

    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    bsp = str(rjb.ROOT / task["bsp"])
    finish = None
    if task.get("stages"):
        finish = [(stage["end_mins"], stage["end_maxs"], FINISH_COLOR) for stage in task["stages"]]
        finish += [(zone["end_mins"], zone["end_maxs"], EXTRA_FINISH_COLOR)
                   for stage in task["stages"] for zone in stage.get("extra_end_zones", [])]
    elif "finish_mins" in task:
        finish = [(task["finish_mins"], task["finish_maxs"], FINISH_COLOR)]
    first_person = view == "first-person"
    loaded = {}

    def geometry():          # the map, loaded once and only if needed
        if "geo" not in loaded:
            loaded["geo"] = mapgeo.for_task(bsp, task)
        return loaded["geo"]

    path_mode, path_rows = (None, None)
    if camera_path:
        import camera_path as cp
        path_mode, path_rows = cp.read_path(camera_path)
        first_person = path_mode == "first-person"
    if path_rows:
        row = lambda i: path_rows[min(max(i - 1, 0), len(path_rows) - 1)]
        cameras = [_eye(s) if first_person else np.array(row(i)[:3]) for i, s in enumerate(states)]
    elif first_person:
        cameras = [_eye(s) for s in states]
    else:
        cameras = chase_camera(states, geometry())

    bursts = _rocket_events(states, geometry)

    jobs = []
    for n, i in enumerate(range(0, len(states), step)):
        state = states[i]
        start = max(0, i - TRAIL_TICKS)
        trail = []
        for s in states[start:i + 1]:      # break the trail where the bot was teleported
            if trail and np.linalg.norm(np.array(s["pos"]) - trail[-1]) > 300.0:
                trail = []
            trail.append(np.array(s["pos"]) + np.array([0.0, 0.0, 4.0]))
        speed = math.hypot(state["vel"][0], state["vel"][1])
        lines = [label,
                 f"tick {i}   {i / rjb.TICK_RATE:6.2f} s",
                 f"horizontal {speed:5.0f} u/s   vertical {state['vel'][2]:+6.0f} u/s",
                 f"{'ground' if state['on_ground'] else 'air'}   health {state['health']}   clip {state['clip']}"]
        fx = None
        if effects:
            segs, seg = [], []
            for s in states[max(0, i - ROCKET_TRAIL_TICKS):i + 1]:
                r = s.get("rocket") if s["rockets_in_flight"] else None
                if r is None or (seg and np.linalg.norm(np.array(r) - seg[-1]) > ROCKET_SWAP):
                    if len(seg) > 1:
                        segs.append([list(p) for p in seg])
                    seg = []
                if r is not None:
                    seg.append(np.array(r))
            if len(seg) > 1:
                if state["rockets_in_flight"]:       # end the trail at the back of the rocket's box
                    back = seg[-1] - seg[-2]
                    seg[-1] = seg[-1] - back / max(np.linalg.norm(back), 1e-6) * 11.0
                segs.append([list(p) for p in seg])
            near = [(list(p), i - t, kind) for t, p, kind in bursts
                    if 0 <= i - t < (BLAST_TICKS if kind == "blast" else FLASH_TICKS)]
            keys = None
            if inputs is not None:      # every input since the last frame, so no press is missed
                covered = inputs[max(0, i - step):min(i, len(inputs))]
                level = lambda values: min(1.0, max([0.0] + values) / FULL_MOVE)
                pressed = lambda bit: 1.0 if any(int(c[0]) & bit for c in covered) else 0.0
                keys = {"w": level([c[1] for c in covered]), "s": level([-c[1] for c in covered]),
                        "d": level([c[2] for c in covered]), "a": level([-c[2] for c in covered]),
                        "jump": pressed(rjb.IN_JUMP), "duck": pressed(rjb.IN_DUCK), "fire": pressed(rjb.IN_ATTACK)}
            fx = {"trails": segs, "bursts": near, "keys": keys}
        rocket = state.get("rocket") if state["rockets_in_flight"] else None
        if path_rows:
            r = row(i)
            angles = (r[3], r[4], FIRST_PERSON_FOV if first_person else 90.0, not first_person)
        elif first_person:
            angles = (state["pitch"], state["yaw"], FIRST_PERSON_FOV, False)
        else:
            angles = None
        jobs.append((state["pos"], list(cameras[i]), rocket,
                     [] if first_person else [list(p) for p in trail[::2]], lines, size, angles, fx))

    # Frames go to the encoder as raw RGB, in order, as the workers finish them. The video is
    # written next to out_path and moved into place only once it is complete.
    partial = out_path.with_name(out_path.stem + ".partial" + out_path.suffix)
    fps = rjb.TICK_RATE / step
    command = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{size[0]}x{size[1]}",
               "-framerate", f"{fps:.4f}", "-i", "-",
               "-vf", f"tpad=stop_mode=clone:stop_duration={hold_seconds}",
               "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20", str(partial)]
    workers = workers or max(1, (os.cpu_count() or 2) - 2)
    encoder = subprocess.Popen(command, stdin=subprocess.PIPE)
    try:
        with multiprocessing.Pool(workers, initializer=_init, initargs=(bsp, task, finish)) as pool:
            for done, frame in enumerate(pool.imap(_frame, jobs, chunksize=4), 1):
                encoder.stdin.write(frame)
                if done % 100 == 0:
                    print(f"  {out_path.name}: {done}/{len(jobs)} frames", flush=True)
        encoder.stdin.close()
        if encoder.wait() != 0:
            raise RuntimeError(f"ffmpeg failed with exit code {encoder.returncode}")
    except BaseException:
        encoder.kill()
        encoder.wait()
        partial.unlink(missing_ok=True)
        raise
    os.replace(partial, out_path)
    return out_path


def replay_states(task, inputs, name):
    """Play inputs once on a fresh server launch and return the per-tick states."""
    out = f"video_{name}"
    with rjb.server_lock(f"video_{name}"):
        results = rjb.evaluate(task, [inputs], mode="fresh", out=out, log=True)
        states = rjb.read_states(rjb.RESULTS / out / f"{out}_f0000_t0000.log")
    return results[0], states


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--task", required=True)
    parser.add_argument("--inputs", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--label", default="")
    parser.add_argument("--step", type=int, default=2, help="draw every Nth tick")
    parser.add_argument("--width", type=int, default=640)
    parser.add_argument("--workers", type=int)
    parser.add_argument("--view", choices=["chase", "first-person"], default="chase")
    parser.add_argument("--camera-path", help="a camera planned by harness/camera_path.py")
    parser.add_argument("--no-effects", action="store_true", help="no rocket effects or keys panel")
    args = parser.parse_args()

    task = rjb.load_task(args.task)
    inputs = rjb.read_input_file(args.inputs)
    result, states = replay_states(task, inputs, Path(args.out).stem)
    print(f"replayed {len(states) - 1} ticks, finished={result['finished']}")
    path = render_video(task, states, args.out, label=args.label, step=args.step,
                        size=(args.width, args.width * 9 // 16), workers=args.workers, view=args.view,
                        camera_path=args.camera_path, inputs=inputs, effects=not args.no_effects)
    print(path)


if __name__ == "__main__":
    main()

"""Offline map geometry for RJBench: collision brushes, traces and renders from a .bsp.

Everything here works from the map file alone, with no game server:

    geo = MapGeometry("downloads/jump_beef/jump_beef.bsp")
    geo.trace(start, end)                    # ray or player-hull trace against solid brushes
    geo.render(position, (pitch, yaw))       # perspective image as a PIL Image
    geo.render_top(center, span)             # top-down view, in world units
    geo.render_section("y", 3024, center, span)   # cross-section through the map

Brushes are classed the way the game treats them when the map loads: world
brushes in the player-solid contents and solid brush entities are traced and
drawn opaque; water (world brushes whose BSP leaves have water contents) is
drawn translucent and left out of traces; triggers and never-solid brush
entities are drawn translucent; func_physbox brushes with the debris flag
(they do not collide with players), effect volumes such as func_dustmotes, and
entities a point_template removes at spawn are left out of everything.

Brushes that no BSP model's leaves list are never tested by the game. With
listed_only=True they are left out of everything; with listed_only=False they
load as world brushes. `for_task` picks the setting a task file's scoring
version uses: completion tasks set it, task files without "scoring" keep the
unlisted brushes.

Limits: brush geometry only (no displacements or static props; the loader
reports how many a map has), and moving brush entities such as doors are
treated as solid where they sit when the map loads.
"""

import math
import re
import lzma
import struct

import numpy as np
from PIL import Image, ImageDraw

# Player collision hulls (origin at the feet).
HULL_STAND = ((-24.0, -24.0, 0.0), (24.0, 24.0, 82.0))
HULL_DUCK = ((-24.0, -24.0, 0.0), (24.0, 24.0, 62.0))
EYE_HEIGHT = 68.0   # soldier, standing

CONTENTS_SOLID = 0x1
CONTENTS_WINDOW = 0x2
CONTENTS_GRATE = 0x8
CONTENTS_WATER = 0x20
CONTENTS_MOVEABLE = 0x4000
CONTENTS_PLAYERCLIP = 0x10000
MASK_PLAYERSOLID = (CONTENTS_SOLID | CONTENTS_MOVEABLE | CONTENTS_PLAYERCLIP
                    | CONTENTS_WINDOW | CONTENTS_GRATE)

SIDE_BEVEL = 1
DIST_EPSILON = 0.03125
NON_SOLID_PREFIXES = ("trigger_", "func_regenerate", "func_respawnroom", "func_nogrenades",
                      "func_nobuild", "func_areaportal", "func_occluder", "func_illusionary")
# Brush entities that only mark a volume for an effect and never collide with anything.
EFFECT_VOLUMES = ("func_dustmotes", "func_dustcloud", "func_smokevolume", "func_precipitation")
SF_PHYSBOX_DEBRIS = 0x4000          # func_physbox*: collides with the world only, not with players
SF_TEMPLATE_KEEP = 0x1              # point_template: "Don't remove template entities"
SF_TRIGGER_CLIENTS = 0x1            # trigger_*: touched by players
SF_TRIGGER_EVERYTHING = 0x40        # trigger_*: touched by everything, players included
BRUSHSOLID_NEVER = 1                # func_brush Solidity: never solid
TF_CLASS_SOLDIER = 3                # the class every task plays, for filter_tf_class

TRIGGER_COLORS = {
    "trigger_teleport": (230, 70, 60),
    "func_regenerate": (70, 200, 90),
    "trigger_catapult": (225, 70, 215),
    "trigger_gravity": (145, 95, 255),
    "water": (40, 110, 235),
    "finish": (60, 190, 255),
}
DEFAULT_TRIGGER_COLOR = (235, 200, 60)
WATER_ALPHA = 0.45
# Translucent volumes pass the depth test this fraction behind what is drawn, so a trigger face that
# lies on a floor or wall tints it evenly.
TRANSLUCENT_DEPTH_SLACK = 1e-4
# Clip brushes are drawn this fraction deeper than they are, so a clip face flush with a wall leaves
# the wall cleanly visible.
CLIP_DEPTH_PUSH = 1e-4


def angle_vectors(pitch, yaw):
    """Source engine forward, right and up vectors for view angles in degrees."""
    p, y = math.radians(pitch), math.radians(yaw)
    forward = np.array([math.cos(p) * math.cos(y), math.cos(p) * math.sin(y), -math.sin(p)])
    right = np.array([math.sin(y), -math.cos(y), 0.0])
    up = np.cross(right, forward)
    return forward, right, up


class Brush:
    def __init__(self, index, contents, normals, dists, bevels, kind, classname, entity):
        self.index = index
        self.contents = contents
        self.normals = normals      # (sides, 3)
        self.dists = dists          # (sides,)
        self.bevels = bevels        # (sides,) bool
        # "solid", "clip" and "entity" block the player; "trigger" (triggers and never-solid brush
        # entities) and "water" do not; "other" is neither drawn nor traced.
        self.kind = kind
        self.classname = classname  # owning entity's class ("worldspawn" for the world)
        self.entity = entity        # owning entity's key values
        self.affects_player = True  # False for a trigger whose spawnflags or filter leave players out
        self.polygons = []          # list of (normal, (n, 3) vertices)
        self.mins = None
        self.maxs = None


def decompress_lump(lump):
    """A Source engine LZMA lump: "LZMA", uncompressed size, compressed size, 5 property bytes,
    then a raw LZMA1 stream with no end marker."""
    actual_size, lzma_size = struct.unpack_from("<II", lump, 4)
    filters = [lzma._decode_filter_properties(lzma.FILTER_LZMA1, lump[12:17])]
    out = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=filters).decompress(
        lump[17:17 + lzma_size], max_length=actual_size)
    if len(out) != actual_size:
        raise ValueError(f"LZMA lump decompressed to {len(out)} bytes, expected {actual_size}")
    return out


def for_task(path, task):
    """The MapGeometry a task file uses: completion tasks load only the brushes the BSP leaves list."""
    return MapGeometry(path, listed_only=task.get("scoring") == "completion")


class MapGeometry:
    def __init__(self, path, listed_only=True):
        self.listed_only = listed_only
        with open(path, "rb") as f:
            self.data = f.read()
        ident, self.version = struct.unpack_from("<4si", self.data, 0)
        if ident != b"VBSP":
            raise ValueError(f"{path} is not a Source engine BSP")
        self.entities = self._parse_entities()
        self.removed = self._template_names()
        self.disabled = self._disabled_at_start()
        self.displacements = len(self._lump(26)) // 176
        self.brushes = self._load_brushes()
        self._build_trace_arrays()

    # -- file parsing -------------------------------------------------------

    def _lump(self, index):
        offset, length, _, _ = struct.unpack_from("<iii4s", self.data, 8 + index * 16)
        lump = self.data[offset:offset + length]
        if lump[:4] == b"LZMA":
            lump = decompress_lump(lump)
        return lump

    def _lump_version(self, index):
        return struct.unpack_from("<iii4s", self.data, 8 + index * 16)[2]

    def _parse_entities(self):
        text = self._lump(0).split(b"\0", 1)[0].decode("latin-1")
        entities = []
        self._blocks = re.findall(r"\{(.*?)\}", text, re.S)
        for block in self._blocks:
            entity = {}
            for key, value in re.findall(r'"([^"]*)"\s+"([^"]*)"', block):
                entity.setdefault(key, value)
            entities.append(entity)
        return entities

    def _template_names(self):
        """Target names of the entities point_templates remove when the map spawns.

        A point_template without the "Don't remove template entities" flag takes the entities named
        in its Template01..Template16 keys out of the map at spawn, so they do not exist in a fresh
        map (a later ForceSpawn makes copies of them)."""
        names = set()
        for entity in self.entities:
            if entity.get("classname") != "point_template":
                continue
            if int(entity.get("spawnflags", "0")) & SF_TEMPLATE_KEEP:
                continue
            names.update(value for key, value in entity.items()
                         if re.fullmatch(r"Template\d\d", key) and value)
        return names

    def _disabled_at_start(self):
        """Target names of entities that a logic_auto OnMapSpawn output disables."""
        names = set()
        for index, entity in enumerate(self.entities):
            if entity.get("classname") != "logic_auto":
                continue
            for output in self._outputs(index, "OnMapSpawn"):
                parts = output.split(",")
                if len(parts) > 1 and parts[1] == "Disable":
                    names.add(parts[0])
        return names

    def _outputs(self, index, name):
        """Every value of one output key of entity `index`. An entity's key values keep the first
        value of each key, so repeated outputs are read from the entity's text."""
        return re.findall(r'"%s"\s+"([^"]*)"' % re.escape(name), self._blocks[index])

    def _passes_filter(self, name, depth=0):
        """Whether the filter entity `name` passes a soldier player with no target name, as at a
        fresh start: True, False, or None where it depends on state the map sets while playing."""
        filters = [e for e in self.entities if e.get("targetname") == name
                   and e.get("classname", "").startswith("filter_")]
        if len(filters) != 1 or depth > 8:
            return None
        entity = filters[0]
        classname = entity["classname"]
        if classname == "filter_tf_class":
            result = entity.get("tfclass") == str(TF_CLASS_SOLDIER)
        elif classname == "filter_activator_class":
            result = entity.get("filterclass") == "player"
        elif classname == "filter_multi":
            parts = [self._passes_filter(entity[key], depth + 1) for key in sorted(entity)
                     if re.fullmatch(r"Filter\d\d", key) and entity[key]]
            if entity.get("filtertype", "0") == "1":     # OR
                result = True if True in parts else (None if None in parts else False)
            else:                                         # AND
                result = False if False in parts else (None if None in parts else True)
        else:
            # Names and damage types change while playing (maps rename players with AddOutput).
            return None
        if result is None:
            return None
        return result != (entity.get("Negated", "0") == "1")

    def _touches_player(self, entity):
        """False when a trigger's spawnflags or filter leave the player out."""
        classname = entity.get("classname", "")
        if classname.startswith("trigger_") and "spawnflags" in entity:
            if not int(entity["spawnflags"]) & (SF_TRIGGER_CLIENTS | SF_TRIGGER_EVERYTHING):
                return False
        if entity.get("filtername"):
            return self._passes_filter(entity["filtername"]) is not False
        return True

    def _bsp_tree(self):
        """Model 0's head node, node rows (plane, front child, back child), planes and leaf contents."""
        if "_tree" not in self.__dict__:
            planes = np.frombuffer(self._lump(1), dtype="<f4").reshape(-1, 5)[:, :4].astype(np.float64)
            nodes = np.frombuffer(self._lump(5), dtype="<i4").reshape(-1, 8)[:, :3]
            leaf_size = 32 if self._lump_version(10) >= 1 else 56
            leafs = np.frombuffer(self._lump(10), dtype="<i4").reshape(-1, leaf_size // 4)[:, 0]
            headnode = struct.unpack_from("<i", self._lump(14), 36)[0]
            self._tree = (headnode, nodes, planes, leafs)
        return self._tree

    def point_contents(self, point):
        """Contents of the world BSP leaf holding `point`: what the game's point-contents test reads,
        for example to decide whether a player is in water."""
        node, nodes, planes, leafs = self._bsp_tree()
        point = np.asarray(point, dtype=np.float64)
        while node >= 0:
            plane, front, back = nodes[node]
            node = front if float(planes[plane, :3] @ point) - planes[plane, 3] >= 0 else back
        return int(leafs[-1 - node])

    def _model_brushes(self):
        """Map each brush index to the index of the brush model that owns it."""
        models = self._lump(14)
        nodes = self._lump(5)
        leafs = self._lump(10)
        leaf_size = 32 if self._lump_version(10) >= 1 else 56
        leafbrushes = np.frombuffer(self._lump(17), dtype="<u2")
        owner = {}
        for m in range(len(models) // 48):
            headnode = struct.unpack_from("<i", models, m * 48 + 36)[0]
            stack = [headnode]
            while stack:
                n = stack.pop()
                if n >= 0:
                    stack.extend(struct.unpack_from("<ii", nodes, n * 32 + 4))
                else:
                    base = (-1 - n) * leaf_size
                    first, count = struct.unpack_from("<HH", leafs, base + 24)
                    for b in leafbrushes[first:first + count]:
                        owner.setdefault(int(b), m)
        return owner

    def _load_brushes(self):
        planes = np.frombuffer(self._lump(1), dtype="<f4").reshape(-1, 5)[:, :4].astype(np.float64)
        sides = np.frombuffer(self._lump(19), dtype="<u2").reshape(-1, 4)
        raw = np.frombuffer(self._lump(18), dtype="<i4").reshape(-1, 3)
        owner = self._model_brushes()

        model_entity = {0: self.entities[0] if self.entities else {"classname": "worldspawn"}}
        for entity in self.entities:
            model = entity.get("model", "")
            if model.startswith("*"):
                model_entity[int(model[1:])] = entity

        brushes = []
        for index, (first, count, contents) in enumerate(raw):
            if index not in owner and self.listed_only:
                # The game finds brushes through the BSP leaves, so a brush that no model's
                # leaves list does not collide with anything.
                continue
            side_rows = sides[first:first + count]
            normals = planes[side_rows[:, 0], :3].copy()
            dists = planes[side_rows[:, 0], 3].copy()
            bevels = side_rows[:, 3] != 0
            entity = model_entity.get(owner.get(index, 0), {"classname": "worldspawn"})
            classname = entity.get("classname", "worldspawn")
            if classname != "worldspawn":
                # Brush entity geometry is stored relative to the entity's origin.
                origin = np.array([float(v) for v in entity.get("origin", "0 0 0").split()])
                dists = dists + normals @ origin
                kind = self._entity_kind(entity)
            elif contents & CONTENTS_PLAYERCLIP and not contents & CONTENTS_SOLID:
                kind = "clip"
            elif contents & MASK_PLAYERSOLID:
                kind = "solid"
            elif contents & CONTENTS_WATER:
                kind = "water"
            else:
                kind = "other"
            brush = Brush(index, int(contents), normals, dists, bevels, kind, classname, entity)
            self._build_polygons(brush)
            if brush.polygons:
                points = np.vstack([p for _, p in brush.polygons])
                brush.mins, brush.maxs = points.min(axis=0), points.max(axis=0)
                if kind == "water" and not self._in_water_leaf(brush, points.mean(axis=0)):
                    # The game reads water from the BSP leaves; a water brush whose leaves have no
                    # water contents does nothing in game.
                    brush.kind = "other"
                if kind == "trigger":
                    brush.affects_player = self._touches_player(entity)
                brushes.append(brush)
        return brushes

    def _in_water_leaf(self, brush, centroid):
        """Whether any of a grid of points inside the brush lies in a BSP leaf with water contents."""
        steps = np.linspace(0.1, 0.9, 5)
        grid = np.stack(np.meshgrid(steps, steps, steps), axis=-1).reshape(-1, 3)
        points = np.vstack([centroid, brush.mins + grid * (brush.maxs - brush.mins)])
        inside = np.all(points @ brush.normals.T - brush.dists <= 0.0, axis=1)
        return any(self.point_contents(p) & CONTENTS_WATER for p in points[inside])

    def _entity_kind(self, entity):
        """How the game treats a brush entity's brushes when the map loads."""
        classname = entity.get("classname", "")
        if entity.get("targetname") in self.removed:
            return "other"
        if (classname.startswith("func_physbox")
                and int(entity.get("spawnflags", "0")) & SF_PHYSBOX_DEBRIS):
            return "other"
        if classname in EFFECT_VOLUMES:
            return "other"
        if classname.startswith(NON_SOLID_PREFIXES):
            return "trigger"
        if classname == "func_brush" and entity.get("Solidity") == str(BRUSHSOLID_NEVER):
            return "trigger"
        return "entity"

    @staticmethod
    def _build_polygons(brush):
        for i in range(len(brush.dists)):
            if brush.bevels[i]:
                continue
            normal, dist = brush.normals[i], brush.dists[i]
            helper = np.array([0.0, 0.0, 1.0]) if abs(normal[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
            u = np.cross(normal, helper)
            u /= np.linalg.norm(u)
            v = np.cross(normal, u)
            center = normal * dist
            size = 131072.0
            poly = [center + u * size + v * size, center - u * size + v * size,
                    center - u * size - v * size, center + u * size - v * size]
            for j in range(len(brush.dists)):
                if j == i or not poly:
                    continue
                n2, d2 = brush.normals[j], brush.dists[j]
                if abs(float(n2 @ normal)) > 0.99999 and abs(d2 - dist * float(n2 @ normal)) < 0.01:
                    continue
                clipped = []
                side = [float(n2 @ p) - d2 for p in poly]
                for k in range(len(poly)):
                    a, b = poly[k], poly[(k + 1) % len(poly)]
                    da, db = side[k], side[(k + 1) % len(poly)]
                    if da <= 0.01:
                        clipped.append(a)
                    if (da > 0.01) != (db > 0.01):
                        clipped.append(a + (b - a) * (da / (da - db)))
                poly = clipped
            if len(poly) >= 3:
                brush.polygons.append((normal, np.array(poly)))

    # -- queries ------------------------------------------------------------

    def summary(self):
        kinds = {}
        for brush in self.brushes:
            kinds[brush.kind] = kinds.get(brush.kind, 0) + 1
        return {"brushes": kinds, "displacements_not_modelled": self.displacements,
                "entities": len(self.entities)}

    def volumes(self, classnames=None):
        """Axis-aligned bounds of every non-solid brush (triggers, regen zones, water).

        Water brushes have classname "water". Catapults add their player speed and launch target
        with the origin of the entity it names (null when the map has no such entity), and their
        launch direction (pitch, yaw, roll) when that origin is null; gravity zones add their
        gravity; pushes add their speed and direction. A volume whose filter or spawnflags leave
        the player out has "affects_player": false, and one that starts disabled (StartDisabled,
        or disabled by the map's logic_auto) has "start_disabled": true.
        """
        out = []
        for brush in self.brushes:
            if brush.kind not in ("trigger", "water"):
                continue
            classname = "water" if brush.kind == "water" else brush.classname
            if classnames and classname not in classnames:
                continue
            entity = brush.entity if brush.kind == "trigger" else {}
            volume = {"classname": classname,
                      "target": entity.get("target", ""),
                      "name": entity.get("targetname", ""),
                      "mins": [round(float(v), 2) for v in brush.mins],
                      "maxs": [round(float(v), 2) for v in brush.maxs]}
            volume.update(self._volume_details(entity))
            if entity.get("filtername"):
                volume["filter"] = entity["filtername"]
            if not brush.affects_player:
                volume["affects_player"] = False
            if entity.get("targetname") in self.disabled or entity.get("StartDisabled") == "1":
                volume["start_disabled"] = True
            out.append(volume)
        return out

    def _volume_details(self, entity):
        """The key values that say what a catapult, gravity zone or push does to the player."""
        classname = entity.get("classname")
        if classname == "trigger_catapult":
            target = entity.get("launchTarget", "")
            origin = self._origin_of(target) if target else None
            details = {"player_speed": float(entity.get("playerSpeed", "0") or 0),
                       "launch_target": target,
                       "launch_target_origin": origin,
                       "use_exact_velocity": entity.get("useExactVelocity", "0") not in ("", "0")}
            if origin is None:
                details["launch_direction"] = [float(v) for v in
                                               entity.get("launchDirection", "0 0 0").split()]
            return details
        if classname == "trigger_gravity":
            return {"gravity": float(entity.get("gravity", "1") or 1)}
        if classname == "trigger_push":
            return {"speed": float(entity.get("speed", "0") or 0),
                    "push_dir": [float(v) for v in entity.get("pushdir", "0 0 0").split()]}
        return {}

    def _origin_of(self, name):
        """Origin of the one entity with target name `name` that exists at spawn, else None."""
        found = [e for e in self.entities if e.get("targetname") == name and "origin" in e
                 and name not in self.removed]
        if len(found) != 1:
            return None
        return [float(v) for v in found[0]["origin"].split()]

    def point_entities(self, classnames):
        out = []
        for entity in self.entities:
            if entity.get("targetname") and entity["targetname"] in self.removed:
                continue
            if entity.get("classname") in classnames and "origin" in entity:
                out.append({"classname": entity["classname"],
                            "name": entity.get("targetname", ""),
                            "origin": [float(v) for v in entity["origin"].split()],
                            "angles": [float(v) for v in entity.get("angles", "0 0 0").split()],
                            "team": entity.get("TeamNum", "")})
        return out

    def _build_trace_arrays(self):
        solid = [b for b in self.brushes if b.kind in ("solid", "clip", "entity")]
        self._trace_brushes = solid
        self._t_normals = np.vstack([b.normals for b in solid])
        self._t_dists = np.concatenate([b.dists for b in solid])
        counts = np.array([len(b.dists) for b in solid])
        self._t_starts = np.concatenate([[0], np.cumsum(counts)[:-1]])
        self._t_counts = counts

    def trace(self, start, end, hull=None):
        """Sweep a point (hull=None) or a box (hull=(mins, maxs)) from start to end.

        Returns fraction (0..1 of the way travelled), end position, the surface
        normal hit (None if nothing was hit), start_solid, and what was hit.
        """
        start = np.asarray(start, dtype=np.float64)
        end = np.asarray(end, dtype=np.float64)
        normals, dists = self._t_normals, self._t_dists
        if hull is not None:
            mins, maxs = np.asarray(hull[0], float), np.asarray(hull[1], float)
            offsets = np.where(normals < 0, maxs, mins)
            dists = dists - np.einsum("ij,ij->i", offsets, normals)
        d1 = normals @ start - dists
        d2 = normals @ end - dists

        outside_both = (d1 > 0) & (d2 >= d1)
        entering = (d1 > d2) & ~((d1 <= 0) & (d2 <= 0))
        leaving = (d1 < d2) & ~((d1 <= 0) & (d2 <= 0))
        with np.errstate(divide="ignore", invalid="ignore"):
            enter_f = np.where(entering, (d1 - DIST_EPSILON) / (d1 - d2), -np.inf)
            leave_f = np.where(leaving, (d1 + DIST_EPSILON) / (d1 - d2), np.inf)
        # A plane the whole move stays in front of means the brush is missed.
        missed = np.maximum.reduceat(outside_both | ((d1 > 0) & (d2 > 0)), self._t_starts)
        enter = np.maximum.reduceat(enter_f, self._t_starts)
        leave = np.minimum.reduceat(leave_f, self._t_starts)
        start_inside = np.minimum.reduceat(d1 <= 0, self._t_starts)

        hit = ~missed & ~start_inside & (enter < leave) & (enter > -np.inf) & (enter < 1.0)
        result = {"fraction": 1.0, "end": end.tolist(), "normal": None,
                  "start_solid": bool(start_inside.any()), "hit": None}
        if hit.any():
            fractions = np.where(hit, np.clip(enter, 0.0, 1.0), np.inf)
            b = int(np.argmin(fractions))
            fraction = float(fractions[b])
            first, count = self._t_starts[b], self._t_counts[b]
            side = first + int(np.argmax(enter_f[first:first + count]))
            brush = self._trace_brushes[b]
            result.update(fraction=fraction,
                          end=(start + (end - start) * fraction).tolist(),
                          normal=self._t_normals[side].tolist(),
                          hit={"kind": brush.kind, "classname": brush.classname,
                               "brush": brush.index})
        return result

    def ground_below(self, position, hull=HULL_STAND, max_drop=4096.0):
        """Where a standing player dropped from `position` would land."""
        position = np.asarray(position, dtype=np.float64)
        return self.trace(position, position - np.array([0.0, 0.0, max_drop]), hull)

    # -- rendering ----------------------------------------------------------

    def _draw_list(self, extra_boxes=None, show_triggers=True):
        """(polygon vertices, normal, base colour, alpha[, depth push]) for everything to draw.

        The brush items are built once per map and shared by every list, which lets the
        rasteriser keep their packed arrays from frame to frame."""
        cache = self.__dict__.setdefault("_brush_items", {})
        if show_triggers not in cache:
            cache[show_triggers] = self._brush_items_for(show_triggers)
        items = list(cache[show_triggers])
        for mins, maxs, color in extra_boxes or []:
            for normal, poly in box_polygons(mins, maxs):
                items.append((poly, normal, color, 0.4))
        return items

    def _brush_items_for(self, show_triggers):
        items = []
        for brush in self.brushes:
            if brush.kind == "other":
                continue
            if brush.kind == "water":
                color, alpha = TRIGGER_COLORS["water"], WATER_ALPHA
            elif brush.kind == "trigger":
                if not show_triggers or brush.classname == "trigger_hurt" or not brush.affects_player:
                    continue
                if brush.classname in ("func_respawnroom", "trigger_multiple"):
                    continue
                color, alpha = TRIGGER_COLORS.get(brush.classname, DEFAULT_TRIGGER_COLOR), 0.35
            elif brush.kind == "clip":
                for normal, poly in brush.polygons:
                    items.append((poly, normal, (170, 130, 200), 1.0, CLIP_DEPTH_PUSH))
                continue
            elif brush.kind == "entity":
                color, alpha = (200, 160, 110), 1.0
            else:
                color, alpha = (185, 185, 190), 1.0
            for normal, poly in brush.polygons:
                items.append((poly, normal, color, alpha))
        return items

    def _rasterize(self, items, origin, right, up, forward, size, focal=None, scale=None,
                   near=4.0, fog=6000.0):
        """Shared z-buffer rasteriser. Perspective when `focal` is set, else orthographic."""
        width, height = size
        color_buf = np.full((height, width, 3), (22, 24, 30), dtype=np.float32)
        depth_buf = np.full((height, width), np.inf, dtype=np.float32)
        basis = np.stack([right, up, forward])
        light = np.array([0.35, 0.25, 0.9])
        light /= np.linalg.norm(light)

        # Opaque geometry first, nearest first so that hidden surfaces fail the depth
        # test before any shading is done; then translucent volumes blended on top.
        def nearest(item):
            return float(((item[0] - origin) @ forward).min())

        items = self._cull(items, origin, basis, size, focal, scale, near)
        opaque = [item for item in items if item[3] >= 1.0]
        if focal is not None:
            # A face pointing away from the camera is hidden by the rest of its brush.
            opaque = [item for item in opaque if float((origin - item[0][0]) @ item[1]) > 0.0]
        opaque.sort(key=nearest)
        for translucent, group in ((False, opaque),
                                   (True, [item for item in items if item[3] < 1.0])):
            for item in group:
                poly, normal, color, alpha = item[:4]
                push = item[4] if len(item) > 4 else 0.0
                cam = (poly - origin) @ basis.T
                if cam[:, 2].max() < near:
                    continue
                if cam[:, 2].min() < near:
                    cam = clip_near(cam, near)
                    if len(cam) < 3:
                        continue
                    world = origin + cam @ basis
                else:
                    world = poly
                if focal is not None:
                    sx = width / 2 + focal * cam[:, 0] / cam[:, 2]
                    sy = height / 2 - focal * cam[:, 1] / cam[:, 2]
                    inv_z = 1.0 / cam[:, 2]
                else:
                    sx = width / 2 + scale * cam[:, 0]
                    sy = height / 2 - scale * cam[:, 1]
                    inv_z = np.ones(len(cam))
                if sx.max() < 0 or sx.min() >= width or sy.max() < 0 or sy.min() >= height:
                    continue
                x0, x1 = max(int(math.floor(sx.min())), 0), min(int(math.ceil(sx.max())), width - 1)
                y0, y1 = max(int(math.floor(sy.min())), 0), min(int(math.ceil(sy.max())), height - 1)
                if x0 > x1 or y0 > y1 or hidden(depth_buf, x0, x1, y0, y1, cam[:, 2], focal is not None,
                                                translucent):
                    continue
                shade = 0.45 + 0.55 * abs(float(normal @ light))
                base = np.array(color, dtype=np.float32) * shade
                for k in range(1, len(cam) - 1):
                    tri = (0, k, k + 1)
                    fill_triangle(color_buf, depth_buf, sx[list(tri)], sy[list(tri)],
                                  cam[list(tri), 2], inv_z[list(tri)], world[list(tri)],
                                  base, alpha, fog, focal is not None, push)
        return Image.fromarray(np.clip(color_buf, 0, 255).astype(np.uint8)), depth_buf

    @staticmethod
    def _pack(items):
        """Per-polygon vertex counts, all vertices in one array, normals and alphas."""
        counts = np.fromiter((len(item[0]) for item in items), dtype=np.intp, count=len(items))
        verts = np.concatenate([item[0] for item in items]).astype(np.float64, copy=False)
        normals = np.array([item[1] for item in items], dtype=np.float64).reshape(-1, 3)
        alpha = np.fromiter((item[3] for item in items), dtype=np.float64, count=len(items))
        return counts, verts, normals, alpha

    def _packed(self, items):
        """_pack(items), reusing the packed arrays of the shared brush list that items starts with."""
        packs = self.__dict__.setdefault("_brush_packs", {})
        for key, brush_items in self.__dict__.get("_brush_items", {}).items():
            n = len(brush_items)
            if n and len(items) >= n and all(a is b for a, b in zip(items, brush_items)):
                if key not in packs:
                    packs[key] = self._pack(brush_items)
                if len(items) == n:
                    return packs[key]
                return tuple(np.concatenate(pair) for pair in zip(packs[key], self._pack(items[n:])))
        return self._pack(items)

    def _cull(self, items, origin, basis, size, focal, scale, near):
        """The items that can put a pixel on screen, in their original order.

        One pass over every polygon at once drops those wholly behind the near plane, wholly
        outside one edge of the view (with a two-pixel margin), or facing away from a perspective
        camera. The tests are conservative: the rasteriser still runs its exact per-polygon tests
        on what is left, so the image is the same as drawing every item.
        """
        if not items:
            return items
        counts, verts, normals, alpha = self._packed(items)
        if counts.min() < 1:
            return items
        starts = np.concatenate(([0], np.cumsum(counts)[:-1]))
        cam = (verts - origin) @ basis.T
        x, y, z = cam[:, 0], cam[:, 1], cam[:, 2]
        width, height = size

        def all_above(values, limit):       # every vertex of the polygon is above limit
            return np.minimum.reduceat(values, starts) > limit

        out = all_above(near - 1e-6 - z, 0.0)            # every vertex behind the near plane
        if focal is not None:
            kx, ky = (width / 2 + 2) / abs(focal), (height / 2 + 2) / abs(focal)
            for edge in (x - kx * z, -x - kx * z, y - ky * z, -y - ky * z):
                out |= all_above(edge, 1e-9 * (1.0 + np.abs(z).max()))
            facing = np.einsum("ij,ij->i", origin - verts[starts], normals)
            out |= (alpha >= 1.0) & (facing < -1e-6 * (1.0 + np.abs(origin).max()))
        else:
            hx, hy = (width / 2 + 2) / abs(scale), (height / 2 + 2) / abs(scale)
            for edge in (x - hx, -x - hx, y - hy, -y - hy):
                out |= all_above(edge, 0.0)
        return [item for item, gone in zip(items, out) if not gone]

    def render(self, position, angles, fov=90.0, size=(960, 540), extra_boxes=None,
               path_points=None, show_triggers=True, eye=True):
        """Perspective view from a player position (feet) and (pitch, yaw) view angles."""
        origin = np.asarray(position, dtype=np.float64)
        if eye:
            origin = origin + np.array([0.0, 0.0, EYE_HEIGHT])
        forward, right, up = angle_vectors(angles[0], angles[1])
        focal = (size[0] / 2) / math.tan(math.radians(fov) / 2)
        items = self._draw_list(extra_boxes, show_triggers)
        image, depth = self._rasterize(items, origin, right, up, forward, size, focal=focal)
        draw = ImageDraw.Draw(image)
        if path_points is not None and len(path_points) > 1:
            cam = (np.asarray(path_points, float) - origin) @ np.stack([right, up, forward]).T
            pts = [(size[0] / 2 + focal * c[0] / c[2], size[1] / 2 - focal * c[1] / c[2])
                   if c[2] > 4 else None for c in cam]
            for a, b in zip(pts, pts[1:]):
                if a and b:
                    draw.line([a, b], fill=(255, 235, 60), width=2)
        draw.text((8, 6), f"pos ({position[0]:.0f}, {position[1]:.0f}, {position[2]:.0f})  "
                          f"pitch {angles[0]:.0f}  yaw {angles[1]:.0f}  fov {fov:.0f}  "
                          f"grid 64 units", fill=(255, 255, 255))
        return image

    def render_top(self, center, span, size=(1000, 700), extra_boxes=None,
                   path_points=None, ceiling=None, show_triggers=True):
        """Top-down view: +x right, +y up. `center` is the world point at the middle
        of the image, `span` the width in world units. Geometry above `ceiling`
        (a z value, default center z + 256) is hidden so roofs do not cover the floor.
        """
        center = np.asarray(center, dtype=np.float64)
        right, up, forward = np.array([1.0, 0, 0]), np.array([0, 1.0, 0]), np.array([0, 0, -1.0])
        top = ceiling if ceiling is not None else center[2] + 256.0
        origin = np.array([center[0], center[1], top])
        scale = size[0] / span
        items = self._draw_list(extra_boxes, show_triggers)
        image, _ = self._rasterize(items, origin, right, up, forward, size, scale=scale,
                                   near=0.0, fog=1e9)
        draw = ImageDraw.Draw(image)
        draw_path(draw, path_points, center, (0, 1), scale, size)
        draw_axes(draw, center, (0, 1), span, scale, size,
                  f"top view (below z={top:.0f})", (255, 255, 255))
        return image

    def render_section(self, axis, value, center, span, size=(1000, 500), extra_boxes=None,
                       path_points=None, show_triggers=True):
        """Cross-section through the map on the plane `axis` = `value`.

        axis "y": x across, z up (a side profile of a course that runs along x).
        axis "x": y across, z up. axis "z": x across, y up (a floor plan at that height).
        Solid is dark, open space is light, water and trigger volumes are tinted.
        `center` is the world point at the middle of the image; `span` is the width.
        The path, if given, is projected onto the plane.
        """
        plane = "xyz".index(axis)
        ax_r, ax_u = {0: (1, 2), 1: (0, 2), 2: (0, 1)}[plane]
        center = np.asarray(center, dtype=np.float64)
        width, height = size
        scale = width / span
        r_vals = center[ax_r] + (np.arange(width) + 0.5 - width / 2) / scale
        u_vals = center[ax_u] - (np.arange(height) + 0.5 - height / 2) / scale
        grid_r, grid_u = np.meshgrid(r_vals, u_vals)

        image = np.full((height, width, 3), (236, 238, 242), dtype=np.float32)
        lines = (np.floor(grid_r / 64.0) + np.floor(grid_u / 64.0)) % 2 == 0
        image[lines] *= 0.955

        fills = {"solid": ((62, 66, 78), 1.0), "clip": ((150, 110, 185), 1.0),
                 "entity": ((190, 140, 80), 1.0)}
        volumes = [(b.normals, b.dists, b.mins, b.maxs, b.kind, b.classname) for b in self.brushes
                   if b.affects_player]
        for mins, maxs, color in extra_boxes or []:
            mins, maxs = np.asarray(mins, float), np.asarray(maxs, float)
            normals = np.vstack([np.eye(3), -np.eye(3)])
            volumes.append((normals, np.concatenate([maxs, -mins]), mins, maxs, "box", color))

        for opaque_pass in (True, False):
            for normals, dists, mins, maxs, kind, classname in volumes:
                if kind == "other" or (kind in fills) != opaque_pass:
                    continue
                if not (mins[plane] <= value <= maxs[plane]):
                    continue
                if kind == "trigger":
                    if not show_triggers or classname in ("trigger_hurt", "func_respawnroom",
                                                          "trigger_multiple"):
                        continue
                    color, alpha = TRIGGER_COLORS.get(classname, DEFAULT_TRIGGER_COLOR), 0.4
                elif kind == "water":
                    color, alpha = TRIGGER_COLORS["water"], WATER_ALPHA
                elif kind == "box":
                    color, alpha = classname, 0.4
                else:
                    color, alpha = fills[kind]
                c0 = np.searchsorted(r_vals, mins[ax_r])
                c1 = np.searchsorted(r_vals, maxs[ax_r])
                r1 = height - np.searchsorted(u_vals[::-1], mins[ax_u])
                r0 = height - np.searchsorted(u_vals[::-1], maxs[ax_u])
                if c0 >= c1 or r0 >= r1:
                    continue
                points = np.empty((r1 - r0, c1 - c0, 3))
                points[..., plane] = value
                points[..., ax_r] = grid_r[r0:r1, c0:c1]
                points[..., ax_u] = grid_u[r0:r1, c0:c1]
                inside = np.all(points @ normals.T - dists <= 0.01, axis=-1)
                region = image[r0:r1, c0:c1]
                region[inside] = region[inside] * (1 - alpha) + np.array(color, np.float32) * alpha

        picture = Image.fromarray(np.clip(image, 0, 255).astype(np.uint8))
        draw = ImageDraw.Draw(picture)
        draw_path(draw, path_points, center, (ax_r, ax_u), scale, size)
        draw_axes(draw, center, (ax_r, ax_u), span, scale, size,
                  f"section at {axis}={value:.0f}", (20, 20, 30))
        return picture


def draw_path(draw, path_points, center, axes, scale, size):
    """Draw a trajectory: yellow line, green dot at the start, red dot at the end."""
    if path_points is None or len(path_points) < 2:
        return
    pts = [(size[0] / 2 + scale * (p[axes[0]] - center[axes[0]]),
            size[1] / 2 - scale * (p[axes[1]] - center[axes[1]])) for p in path_points]
    draw.line(pts, fill=(240, 150, 0), width=3)
    for point, color in ((pts[0], (40, 200, 70)), (pts[-1], (230, 50, 50))):
        draw.ellipse([point[0] - 5, point[1] - 5, point[0] + 5, point[1] + 5], fill=color)


def draw_axes(draw, center, axes, span, scale, size, title, color):
    """Coordinate ticks along the bottom and left edges, and a caption."""
    names = "xyz"
    step = nice_step(span / 8)
    half_w, half_h = span / 2, span * size[1] / size[0] / 2
    value = math.ceil((center[axes[0]] - half_w) / step) * step
    while value <= center[axes[0]] + half_w:
        x = size[0] / 2 + scale * (value - center[axes[0]])
        draw.line([(x, size[1] - 14), (x, size[1])], fill=color)
        draw.text((x + 3, size[1] - 13), f"{value:.0f}", fill=color)
        value += step
    value = math.ceil((center[axes[1]] - half_h) / step) * step
    while value <= center[axes[1]] + half_h:
        y = size[1] / 2 - scale * (value - center[axes[1]])
        draw.line([(0, y), (14, y)], fill=color)
        draw.text((16, y - 6), f"{value:.0f}", fill=color)
        value += step
    draw.text((8, 6), f"{title}: {names[axes[0]]} across, {names[axes[1]]} up, "
                      f"{span:.0f} units wide, grid 64 units", fill=color)


def nice_step(raw):
    power = 10 ** math.floor(math.log10(max(raw, 1e-9)))
    for multiple in (1, 2, 5, 10):
        if raw <= multiple * power:
            return multiple * power
    return 10 * power


def box_polygons(mins, maxs):
    """The six faces of an axis-aligned box as (normal, vertices)."""
    x0, y0, z0 = mins
    x1, y1, z1 = maxs
    faces = [
        ((1, 0, 0), [(x1, y0, z0), (x1, y1, z0), (x1, y1, z1), (x1, y0, z1)]),
        ((-1, 0, 0), [(x0, y0, z0), (x0, y0, z1), (x0, y1, z1), (x0, y1, z0)]),
        ((0, 1, 0), [(x0, y1, z0), (x0, y1, z1), (x1, y1, z1), (x1, y1, z0)]),
        ((0, -1, 0), [(x0, y0, z0), (x1, y0, z0), (x1, y0, z1), (x0, y0, z1)]),
        ((0, 0, 1), [(x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]),
        ((0, 0, -1), [(x0, y0, z0), (x0, y1, z0), (x1, y1, z0), (x1, y0, z0)]),
    ]
    return [(np.array(n, float), np.array(v, float)) for n, v in faces]


def clip_near(cam, near):
    """Clip a camera-space polygon against the plane z = near."""
    out = []
    for k in range(len(cam)):
        a, b = cam[k], cam[(k + 1) % len(cam)]
        if a[2] >= near:
            out.append(a)
        if (a[2] >= near) != (b[2] >= near):
            t = (near - a[2]) / (b[2] - a[2])
            out.append(a + (b - a) * t)
    return np.array(out) if out else np.zeros((0, 3))


def hidden(depth_buf, x0, x1, y0, y1, z, perspective, translucent=False):
    """True when nothing with camera depths z, drawn inside the pixel box, can pass the depth test.

    Inside a triangle the depth is never nearer than its nearest vertex, less the small slack the
    rasteriser's edge tolerance allows, so a box already covered by nearer pixels is skipped. That
    slack bound holds in perspective while the far vertex is under about 5e5 times as deep as the
    near one, so beyond 1e5 nothing is skipped.
    """
    lo, hi = float(z.min()), float(z.max())
    if perspective and hi > 1e5 * lo:
        return False
    bound = lo / (1.0 + 1e-5) if perspective else lo - 1e-5 * (hi - lo) - 1e-9 * (1.0 + abs(lo))
    region = float(depth_buf[y0:y1 + 1, x0:x1 + 1].max())
    return bound >= (region * (1.0 + TRANSLUCENT_DEPTH_SLACK) if translucent else region)


def fill_triangle(color_buf, depth_buf, sx, sy, z, inv_z, world, base, alpha, fog, perspective, push=0.0):
    height, width = depth_buf.shape
    x0 = max(int(math.floor(sx.min())), 0)
    x1 = min(int(math.ceil(sx.max())), width - 1)
    y0 = max(int(math.floor(sy.min())), 0)
    y1 = min(int(math.ceil(sy.max())), height - 1)
    if x0 > x1 or y0 > y1:
        return
    area = (sx[1] - sx[0]) * (sy[2] - sy[0]) - (sx[2] - sx[0]) * (sy[1] - sy[0])
    if abs(area) < 1e-9 or hidden(depth_buf, x0, x1, y0, y1, z, perspective, alpha < 1.0):
        return
    px = (np.arange(x0, x1 + 1) + 0.5)[None, :]
    py = (np.arange(y0, y1 + 1) + 0.5)[:, None]
    w0 = ((sx[1] - px) * (sy[2] - py) - (sx[2] - px) * (sy[1] - py)) / area
    w1 = ((sx[2] - px) * (sy[0] - py) - (sx[0] - px) * (sy[2] - py)) / area
    w2 = 1.0 - w0 - w1
    inside = (w0 >= -1e-6) & (w1 >= -1e-6) & (w2 >= -1e-6)
    if not inside.any():
        return
    # Depth first: most pixels are hidden, and those need no shading.
    if perspective:
        iz = w0 * inv_z[0] + w1 * inv_z[1] + w2 * inv_z[2]
        depth = 1.0 / iz
    else:
        depth = w0 * z[0] + w1 * z[1] + w2 * z[2]
    region_depth = depth_buf[y0:y1 + 1, x0:x1 + 1]
    tested = depth * (1.0 + push) if push else depth
    if alpha >= 1.0:
        visible = inside & (tested < region_depth)
    else:
        visible = inside & (tested < region_depth * (1.0 + TRANSLUCENT_DEPTH_SLACK))
    if not visible.any():
        return
    v0, v1, v2, vdepth = w0[visible], w1[visible], w2[visible], depth[visible]
    if perspective:
        # Perspective-correct interpolation of world position.
        wpos = (v0[:, None] * world[0] * inv_z[0] + v1[:, None] * world[1] * inv_z[1]
                + v2[:, None] * world[2] * inv_z[2]) * vdepth[:, None]
    else:
        wpos = v0[:, None] * world[0] + v1[:, None] * world[1] + v2[:, None] * world[2]
    # 64-unit checker so distances can be read off the image, with fog for depth.
    cells = np.floor(wpos / 64.0 + 1e-3).astype(np.int64).sum(axis=-1)
    checker = np.where(cells % 2 == 0, 1.0, 0.86)
    fade = np.clip(1.0 - vdepth / fog, 0.25, 1.0)
    shaded = base[None, :] * (checker * fade)[:, None]
    region_color = color_buf[y0:y1 + 1, x0:x1 + 1]
    if alpha >= 1.0:
        region_color[visible] = shaded
        region_depth[visible] = tested[visible]
    else:
        region_color[visible] = region_color[visible] * (1 - alpha) + shaded * alpha

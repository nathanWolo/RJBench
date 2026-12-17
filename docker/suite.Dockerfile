# The completion-track image: the rjbench image plus every map of a suite, with the current harness,
# tasks and jump files. Build the rjbench image first (see the Dockerfile), put the other maps' .bsp
# files in one folder, and from the RJBench folder:
#
#   docker build -f docker/suite.Dockerfile --build-context maps=<folder with the .bsp files> \
#       -t rjbench-public:v1.0 .
#
# Each map is checked against the sha256 in the task files that use it, and the build fails if a
# task's map is missing or does not match.

ARG BASE=rjbench-public:base
FROM ${BASE}

COPY --from=maps --chown=rjb:rjb . /tmp/maps/
RUN for f in /tmp/maps/*.bsp; do \
      name=$(basename "$f" .bsp); \
      mkdir -p downloads/$name && cp "$f" downloads/$name/$name.bsp && cp "$f" server/tf/maps/$name.bsp; \
    done \
 && rm -rf /tmp/maps

# The replay plugin, compiled as the main Dockerfile does, so the image runs the repo's plugin.
COPY --chown=rjb:rjb plugin/rjb_replay.sp plugin/rjb_replay.sp
RUN cd server/tf/addons/sourcemod/scripting \
 && ./spcomp64 $RJB_HOME/plugin/rjb_replay.sp -iinclude \
      -o$RJB_HOME/server/tf/addons/sourcemod/plugins/rjb_replay.smx

# The rocket desync fix that jump servers run (the fix in jumpQoL, for 64-bit servers): each rocket is
# simulated with its owner's user commands, as on jump servers. It is fetched at a fixed
# commit and checked against its sha256. It acts for human players only; RJBench's runner is a bot, so
# the build makes it act for every player but SourceTV and replay.
ARG DESYNCFIX_COMMIT=7ef400d2e61b3bfcf216b2461a03598a0845ff6a
ARG DESYNCFIX_SP_SHA256=9b20b4444c5ffcbf8ccd6c85956cc8782a981ee21889423c4794b5187e879ff8
ARG DESYNCFIX_GAMEDATA_SHA256=8562922e70b6504b95247295c9da9dc9248fe81a2248d3c91253739ae7813caa
RUN base=https://raw.githubusercontent.com/llaurenss/TF2-DesyncFix/$DESYNCFIX_COMMIT \
 && curl -fsSL "$base/scripting/desyncfix.sp" -o /tmp/desyncfix.sp \
 && curl -fsSL "$base/gamedata/desyncfix.txt" -o server/tf/addons/sourcemod/gamedata/desyncfix.txt \
 && echo "$DESYNCFIX_SP_SHA256  /tmp/desyncfix.sp" | sha256sum -c - \
 && echo "$DESYNCFIX_GAMEDATA_SHA256  server/tf/addons/sourcemod/gamedata/desyncfix.txt" | sha256sum -c - \
 && test "$(grep -c '&& !IsFakeClient(client);' /tmp/desyncfix.sp)" = 1 \
 && sed -i 's/&& !IsFakeClient(client);/\&\& !IsClientSourceTV(client) \&\& !IsClientReplay(client);/' /tmp/desyncfix.sp \
 && cd server/tf/addons/sourcemod/scripting \
 && ./spcomp64 /tmp/desyncfix.sp -iinclude -o$RJB_HOME/server/tf/addons/sourcemod/plugins/desyncfix.smx \
 && rm /tmp/desyncfix.sp

# Replace the base image's harness and tasks outright, so nothing it had and the build context leaves
# out (see .dockerignore) survives.
RUN rm -rf harness tasks
COPY --chown=rjb:rjb harness harness
COPY --chown=rjb:rjb tasks/*.json tasks/
COPY --chown=rjb:rjb --chmod=755 docker/entrypoint.sh docker/selftest.py docker/

RUN python - <<'PY'
import glob, hashlib, json, os
for path in sorted(glob.glob("tasks/*.json")):
    task = json.load(open(path))
    bsp = task.get("bsp")
    if not bsp:
        continue
    if not os.path.exists(bsp):
        raise SystemExit(f"{path}: map {bsp} is missing; add its .bsp to the maps build context")
    digest = hashlib.sha256(open(bsp, "rb").read()).hexdigest()
    if task.get("map_sha256") and digest.lower() != task["map_sha256"].lower():
        raise SystemExit(f"{path}: {bsp} has sha256 {digest}, the task expects {task['map_sha256']}")
    print(f"{path}: {bsp} ok")
PY

# A map's first launch in a new install plays very slightly differently from later ones (see the
# Dockerfile). Launch every map once here, then require two more launches of it to agree.
RUN for task in tasks/jump_*_full.json; do \
      set -e; python -c "print('\n'.join(['8 450 0 0 0 0'] * 300))" > /tmp/walk.txt; \
      (python docker/selftest.py /tmp/walk.txt "$task" > /dev/null || true) \
        && python docker/selftest.py /tmp/walk.txt "$task" > /tmp/selftest.json \
        || { cat /tmp/selftest.json; echo "$task: not deterministic"; exit 1; }; \
      echo "$task: deterministic"; \
    done \
 && rm -rf results/* server/tf/console_*.log /tmp/walk.txt /tmp/selftest.json

# The jump files and suites, last: they change most often.
COPY --chown=rjb:rjb tasks/jumps tasks/jumps
COPY --chown=rjb:rjb suites suites

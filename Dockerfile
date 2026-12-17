# RJBench in one image: the TF2 dedicated server, MetaMod:Source, SourceMod, the replay
# plugin, the map, and the Python harness.
#
#   docker build -t rjbench-public:base .
#   docker run --rm rjbench-public:base selftest
#
# That build downloads the TF2 server from Steam (about 12 GB). To build from a saved copy
# of the server instead (see README.md), with no Steam download:
#
#   docker build --build-arg TF2_SOURCE=archive --build-context tf2=/folder/with/archive -t rjbench-public:base .
#
# Either way the build needs about 60 GB of free disk.

# steam = download the server with SteamCMD; archive = unpack tf2-server.tar.zst from the
# build context named "tf2".
ARG TF2_SOURCE=steam

FROM ubuntu:24.04 AS base

ENV DEBIAN_FRONTEND=noninteractive \
    LANG=C.UTF-8 \
    RJB_HOME=/opt/rjbench

# 32-bit libraries are for SteamCMD and SourceMod's 32-bit compiler; the server is 64-bit.
RUN dpkg --add-architecture i386 \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      ca-certificates curl bzip2 zstd tar git tini \
      lib32gcc-s1 lib32stdc++6 libc6:i386 \
      libstdc++6 libcurl4t64 libcurl3t64-gnutls libncurses6 libtinfo6 \
      python3 python3-venv \
 && rm -rf /var/lib/apt/lists/*

# The server refuses to be useful as root, and so do most agent CLIs.
RUN useradd --create-home --shell /bin/bash rjb \
 && mkdir -p $RJB_HOME /opt/steamcmd \
 && chown -R rjb:rjb $RJB_HOME /opt/steamcmd
USER rjb
WORKDIR $RJB_HOME

# --- TF2 dedicated server (Steam app 232250), one of two ways ---------------------------
# Both leave the server in $RJB_HOME/server and Steam's client library beside it.
FROM base AS tf2-steam
RUN curl -fsSL https://steamcdn-a.akamaihd.net/client/installer/steamcmd_linux.tar.gz \
      | tar -xz -C /opt/steamcmd \
 && for attempt in 1 2 3; do \
      /opt/steamcmd/steamcmd.sh +force_install_dir $RJB_HOME/server +login anonymous \
          +app_update 232250 validate +quit && break; \
      echo "steamcmd attempt $attempt failed; retrying"; \
    done \
 && test -x $RJB_HOME/server/srcds_linux64 \
 && cp /opt/steamcmd/linux64/steamclient.so $RJB_HOME/steamclient.so \
 && rm -rf /home/rjb/Steam /opt/steamcmd/* $RJB_HOME/server/steamapps/downloading

# Stands in for the "tf2" build context when none is given.
FROM scratch AS tf2

FROM base AS tf2-archive
RUN --mount=type=bind,from=tf2,target=/tf2 \
    test -f /tf2/tf2-server.tar.zst \
      || { echo "no tf2-server.tar.zst: pass --build-context tf2=<folder>"; exit 1; } \
 && zstd -dc /tf2/tf2-server.tar.zst | tar -x -C $RJB_HOME \
 && test -x $RJB_HOME/server/srcds_linux64

FROM tf2-${TF2_SOURCE}

ARG MMS_URL=https://github.com/alliedmodders/metamod-source/releases/download/1.12.0.1231/mmsource-1.12.0-git1231-linux.tar.gz
ARG SM_URL=https://github.com/alliedmodders/sourcemod/releases/download/1.12.0.7263/sourcemod-1.12.0-git7263-linux.tar.gz
ARG MAP_URL=https://static.tempus2.xyz/tempus/server/maps/jump_beef.bsp.bz2
ARG MAP_SHA256=b2e22010b56aa03387c76396a55f2fb83cdeb72a9562ed16cfb656a747e58959

# The game build this image runs (printed in the build log).
RUN mkdir -p /home/rjb/.steam/sdk64 \
 && mv $RJB_HOME/steamclient.so /home/rjb/.steam/sdk64/steamclient.so \
 && grep '"buildid"' server/steamapps/appmanifest_232250.acf

# --- MetaMod:Source and SourceMod -------------------------------------------------------
RUN curl -fsSL "$MMS_URL" | tar -xz -C server/tf \
 && curl -fsSL "$SM_URL"  | tar -xz -C server/tf \
 && printf '"Plugin"\n{\n\t"file"\t"addons/metamod/bin/linux64/server"\n}\n' \
      > server/tf/addons/metamod_x64.vdf \
 && mkdir -p server/tf/addons/sourcemod/data/rjb

# --- The map ----------------------------------------------------------------------------
RUN mkdir -p downloads/jump_beef \
 && curl -fsSL "$MAP_URL" | bunzip2 > downloads/jump_beef/jump_beef.bsp \
 && echo "$MAP_SHA256  downloads/jump_beef/jump_beef.bsp" | sha256sum -c - \
 && cp downloads/jump_beef/jump_beef.bsp server/tf/maps/jump_beef.bsp

# --- Python --------------------------------------------------------------------------------
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/home/rjb/venv \
    UV_LINK_MODE=copy \
    PATH=/home/rjb/venv/bin:$PATH
COPY --chown=rjb:rjb pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# --- The plugin and the harness (last: these change most often) ------------------------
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
COPY --chown=rjb:rjb harness harness
COPY --chown=rjb:rjb tasks tasks
COPY --chown=rjb:rjb --chmod=755 docker/entrypoint.sh docker/selftest.py docker/


# The first launch of a new install writes SourceMod's config files and Steam's caches,
# and plays very slightly differently from every later launch. Do it here, so that every
# launch in a container is a "later" one; the second self-test must then pass.
RUN mkdir -p results /home/rjb/work \
 && (python docker/selftest.py || true) \
 && python docker/selftest.py \
 && rm -rf results/* server/tf/console_*.log

# Results (ledgers, logs, videos) go here; mount a volume to keep them.
VOLUME $RJB_HOME/results
# An agent's working folder; mount one per trial.
VOLUME /home/rjb/work

ENTRYPOINT ["/usr/bin/tini", "--", "/opt/rjbench/docker/entrypoint.sh"]
CMD ["bash"]

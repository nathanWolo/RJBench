#!/bin/bash
# Run one RJBench trial: an agent CLI working inside the rjbench container.
#
#   runner/run_trial.sh smoke
#       Check that the agent answers from inside the container, and show which tools it has.
#
#   runner/run_trial.sh trial <task.json> <time limit> <trial dir>
#       Start a trial of <task.json> (for example tasks/jump_beef_beginner.json) with a time
#       limit such as 300, 5m, 90m or 8h. <trial dir> must not exist yet; its name becomes
#       the run id. It ends up holding:
#         task.json, prompt.md   the task copy (with its "run" id) and the prompt as sent
#         work/                  the agent's folder, /home/rjb/work in the container
#         results/               the toolkit's ledger, logs and best inputs
#         transcript.*           the agent's session, written outside anything it can see
#         agent-state/           the agent's own session files, so a session can be resumed
#         agent.json             the agent, model, effort, the binary's version and sha256, and
#                                the image and its image ID
#
#   runner/run_trial.sh suite <suite file> <time limit> <trial dir>
#       Start a completion-track trial of a suite, given by its path in the image (for example
#       suites/completion.json): every jump of the suite's maps, all open from the start, one
#       point per jump. The trial dir holds suite/ (one task file per jump, as the agent sees
#       them, and the index suite.json) in place of task.json; otherwise it is as for trial. The
#       image must have every map of the suite (docker/suite.Dockerfile). A suite trial has no
#       plateau stop.
#
#   runner/run_trial.sh revive <trial dir>
#       Restart a trial that stopped early because the agent's model was unavailable or the
#       machine running it stopped. The time from the first failed session, or from the trial's
#       last recorded activity when it has no exit record, to now is added back to the toolkit's
#       clock, and the trial keeps its files, ledger and best results. If the trial's agent-state
#       folder holds the agent's session, that session is resumed with a note saying how much
#       time is left; otherwise a fresh session starts with the original prompt and the note in
#       front. Revive compares AGENT, MODEL, EFFORT and the sha256 of AGENT_BIN with the
#       trial's agent.json and stops, naming both values, when any of them differs. It also
#       stops when $IMAGE has another image ID than the one agent.json records, since the
#       image's harness scores the trial. A trial folder without agent.json, or with one that
#       records no image ID, revives with a warning that its agent or image could not be checked.
#
# Settings (environment variables):
#   AGENT        claude (default), codex or agy
#   AGENT_BIN    the agent's Linux x86-64 binary, mounted read-only (for claude, CLAUDE_BIN
#                also works)
#   MODEL        default: claude-opus-5-5 (claude), gpt-6.3-astra (codex). Required for agy.
#   RJB_AUTH     api or subscription. Defaults to api for Claude and subscription otherwise.
#   EFFORT       reasoning effort, default max
#   Credentials:
#     claude     API: ANTHROPIC_API_KEY. Subscription: CLAUDE_CODE_OAUTH_TOKEN.
#     codex      Subscription: RJB_CODEX_AUTH (default ~/.codex/auth.json).
#                API: CODEX_API_KEY or OPENAI_API_KEY.
#     agy        RJB_AGY_TOKEN pointing at the Antigravity CLI OAuth file
#   IMAGE        default rjbench
#   CPUSET       host cores to pin the trial's container to (docker --cpuset-cpus), such as 0-1;
#                inside the container nproc then reports that many cores
#   CPUS         CPU time the container may use, in cores (docker --cpus); unset for no limit.
#                Give trials run side by side equal shares with either setting. The prompt
#                tells the agent its share, since os.cpu_count() always reports the host's cores.
#   GRACE_S      seconds after the time limit for the agent's final report before it is
#                stopped, default 120
#   PLATEAU      end the trial early if this long, such as 45m, passes without a new best full
#                run from the start (simulated or submitted), counting from the clock's start.
#                The toolkit then closes as it does at the time limit, and the agent gets
#                GRACE_S for its report. The prompt tells the agent. Off unless set.
#   SEED_WORK    a folder whose files the agent's work folder starts with, such as an earlier trial's
#                work folder, to carry its code and notes into a new trial. The prompt says so.
#   REVIVE_GRANT_S  for revive: the seconds to give the trial, in place of the time it had left when it
#                stopped, for time the model API refused requests (rate limits); the trial resumes with
#                this much time however it ended, and the resume message says why.
#   RESUMES      how many times to resume an agent that ends its session while more than a
#                minute is left; default 10 plus 2 per hour of the time limit, 0 for none.
#                The resume message gives the time left, the best official result, the best
#                full run and the plateau window left. The prompt tells the agent, and each
#                resume is logged in the transcript.
#
# Each agent gets only shell and file tools: no MCP servers, web search, subagents, skills,
# plugins, auto-memory, instruction files (CLAUDE.md, AGENTS.md and the like) or hooks. Its
# settings come from the runner's read-only files, and its home config is restored from them
# before each session, so every session starts with the same settings, features and
# instructions; only the agent's saved session, which a resume replays, carries over. The prompt
# (runner/prompt.md) also forbids starting other model sessions and using the internet, which
# the container cannot block, because the model's API needs outbound access. The runner
# mounts runner files and file-based logins through a temporary Docker volume.
# Keys and OAuth tokens use a mode-600 env file. The agent can read its credentials.
# Both the volume and the temporary files are removed when the script exits.
#
# When a trial ends, secret values are redacted from the transcript and the agent's files, and
# the best official inputs are replayed twice on a fresh container against the clean task copy,
# so the verified score does not depend on anything the agent could change. The replay runs only
# in the image the trial started with: when $IMAGE has another image ID by then, the script stops
# before it and says so.
set -euo pipefail

RUNNER=$(cd "$(dirname "$0")" && pwd)
AGENT=${AGENT:-claude}
IMAGE=${IMAGE:-rjbench-public:v1.0}
# Antigravity encodes the reasoning effort in Gemini's model ID.
if [ "$AGENT" = agy ] && [[ ${MODEL:-} =~ -(low|medium|high|xhigh|max)$ ]]; then
  EFFORT=${EFFORT:-${BASH_REMATCH[1]}}
fi
EFFORT=${EFFORT:-max}
GRACE_S=${GRACE_S:-120}

die() { echo "run_trial.sh: $*" >&2; exit 1; }

[[ $GRACE_S =~ ^[0-9]+$ ]] || die "GRACE_S must be a whole number of seconds"
GRACE_S=$((10#$GRACE_S))
RESUMES=${RESUMES:-auto}
[[ $RESUMES =~ ^([0-9]+|auto)$ ]] || die "RESUMES must be a whole number or auto"
[ -z "${CPUSET:-}" ] || [[ $CPUSET =~ ^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$ ]] \
  || die "CPUSET must be a list of cores such as 0-1 or 2,5"
[ -z "${CPUS:-}" ] || [[ $CPUS =~ ^[0-9]+(\.[0-9]+)?$ ]] || die "CPUS must be a number of cores"
[ "$RESUMES" = auto ] || RESUMES=$((10#$RESUMES))
[ "$AGENT" = claude ] && AGENT_BIN=${AGENT_BIN:-${CLAUDE_BIN:-}}
[ -n "${AGENT_BIN:-}" ] || die "set AGENT_BIN to the $AGENT binary (Linux x86-64)"
[ -x "$AGENT_BIN" ] || die "AGENT_BIN is not an executable file: $AGENT_BIN"
AGENT_BIN=$(readlink -f "$AGENT_BIN")
[ $(( 0$(stat -c %a "$AGENT_BIN") & 05 )) -eq 5 ] \
  || die "uid 1001 runs the agent, so AGENT_BIN needs o+rx: chmod o+rx $AGENT_BIN"
case "$AGENT" in
  claude) BIN_NAME=claude ;;
  codex) BIN_NAME=codex ;;
  agy) BIN_NAME=agy ;;
  *) die "AGENT must be claude, codex or agy" ;;
esac

# --- Secrets and runner files --------------------------------------------------------------
# $SECRETS (mode 700) holds the container's env file, the list of secret values to scrub
# ($SECRETS/redact) and $PUB, the runner files and credentials for the container. publish copies
# $PUB into the Docker volume $PUB_VOL, which containers mount at /run/rjb: there the files belong
# to the container user (uid 1001) and are read-only, and on the host they stay in $SECRETS.
SECRETS=$(mktemp -d)
chmod 700 "$SECRETS"
mkdir -m 700 "$SECRETS/pub"
(umask 077; : > "$SECRETS/env"; : > "$SECRETS/redact")
PUB=$SECRETS/pub
PUB_VOL=rjb-pub-$(basename "$SECRETS" | tr -c 'A-Za-z0-9_.\n-' -)

publish() {   # copy files from $PUB (all of them by default) into $PUB_VOL, each one atomically
  (cd "$PUB" && tar -cf - "${@:-.}") | docker run --rm -i --user root --network none \
    -v "$PUB_VOL:/v" --entrypoint sh "$IMAGE" -c '
      set -e
      mkdir -p /v/.stage
      tar -C /v/.stage -xf -
      for f in /v/.stage/* /v/.stage/.[!.]*; do
        [ -e "$f" ] || continue
        chown 1001:1001 "$f"; chmod 400 "$f"; mv -f "$f" /v/
      done
      chown 1001:1001 /v; chmod 500 /v'
}

TRIAL="" CONTAINER=""
cleanup() {
  trap '' INT TERM    # let every step below finish
  [ -n "$CONTAINER" ] && docker stop -t 10 "$CONTAINER" >/dev/null 2>&1 || true
  docker volume rm -f "$PUB_VOL" >/dev/null 2>&1 || true
  if [ -n "$TRIAL" ] && [ -d "$TRIAL/work" ]; then
    # Hand the trial's files back to the host user, then scrub secrets from everything kept.
    docker run --rm --user root --entrypoint chown -v "$TRIAL:/trial" "$IMAGE" \
      -R "$(id -u):$(id -g)" /trial/work /trial/results /trial/agent-state >/dev/null 2>&1 || true
    python3 -I - "$SECRETS/redact" "$TRIAL" <<'PY' || echo "run_trial.sh: redaction failed" >&2
import os, stat, sys
values = sorted({v.strip() for v in open(sys.argv[1]) if len(v.strip()) >= 16}, key=len, reverse=True)
values = [v.encode() for v in values] + [v.replace("/", "\\/").encode() for v in values if "/" in v]
trial = sys.argv[2]
paths = [os.path.join(trial, n) for n in os.listdir(trial) if n.startswith("transcript.")]
for top in ("work", "results", "agent-state"):
    for root, _, files in os.walk(os.path.join(trial, top)):
        paths += [os.path.join(root, f) for f in files]
for path in paths:
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_size > 200_000_000:
            continue
        with open(path, "rb") as f:
            data = f.read()
        new = data
        for v in values:
            new = new.replace(v, b"[REDACTED]")
        if new != data:
            with open(path, "wb") as f:
                f.write(new)
    except OSError as e:
        print(f"run_trial.sh: could not redact {path}: {e}", file=sys.stderr)
PY
  fi
  rm -rf "$SECRETS"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

# Forward only the selected credential to the disposable container.
pass_secret() {
  local name=$1 value=$2
  [[ -n "$value" && "$value" != *[[:space:]]* ]] || die "set $name to a nonempty, single-line credential"
  printf '%s=%s\n' "$name" "$value" >> "$SECRETS/env"
  printf '%s\n' "$value" >> "$SECRETS/redact"
}
# --- The agent -----------------------------------------------------------------------------
# $PUB/setup.sh prepares the agent's home in the container; it runs when the container starts
# and again at the start of every session (start.sh and resume.sh), so it restores the agent's
# config each time and keeps its session files. $PUB/start.sh runs the agent on the prompt file
# given as $1, and $PUB/resume.sh continues its latest session with the message $1.
# $PUB/agent.sh (below) runs start.sh, then resume.sh while time is left.
DOCKER=(docker run --rm --env-file "$SECRETS/env" -v "$PUB_VOL:/run/rjb:ro"
        -v "$AGENT_BIN:/usr/local/bin/$BIN_NAME:ro")
if [ "${RJB_OFFLINE:-0}" = 1 ]; then DOCKER+=(--network none); fi
PERSONAL_AUTH=""
q() { printf '%q ' "$@"; }

case "$AGENT" in
  claude)
    case "${RJB_AUTH:=api}" in
      api) pass_secret ANTHROPIC_API_KEY "${ANTHROPIC_API_KEY:-}" ;;
      subscription) pass_secret CLAUDE_CODE_OAUTH_TOKEN "${CLAUDE_CODE_OAUTH_TOKEN:-}" ;;
      *) die "Claude requires RJB_AUTH=subscription or api" ;;
    esac
    MODEL=${MODEL:-claude-opus-5-5}
    SMALL_MODEL=claude-haiku-5-5
    echo '{"disableAllHooks": true}' > "$PUB/claude-settings.json"
    # The agent's settings are only /run/rjb/claude-settings.json (--setting-sources ""), and
    # Claude Code loads no CLAUDE.md, CLAUDE.local.md, rules or AGENTS.md files. setup.sh
    # empties ~/.claude except projects and removes ~/.claude.json, whose env field Claude Code
    # applies whatever --setting-sources says.
    printf '%s\n' 'set -e' 'mkdir -p ~/.claude' \
      'find ~/.claude -mindepth 1 -maxdepth 1 ! -name projects -exec rm -rf {} +' \
      'rm -rf ~/.claude.json ~/.claude.json.*' > "$PUB/setup.sh"
    printf '%s\n' "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1" "CLAUDE_CODE_DISABLE_AUTO_MEMORY=1" \
      "CLAUDE_CODE_DISABLE_CLAUDE_MDS=1" \
      "ANTHROPIC_DEFAULT_HAIKU_MODEL=$SMALL_MODEL" "ANTHROPIC_SMALL_FAST_MODEL=$SMALL_MODEL" \
      >> "$SECRETS/env"
    FLAGS=$(q --model "$MODEL" --effort "$EFFORT" \
      --tools Bash,Read,Write,Edit --strict-mcp-config --disable-slash-commands \
      --setting-sources "" --settings /run/rjb/claude-settings.json \
      --dangerously-skip-permissions --add-dir /opt/rjbench --output-format stream-json --verbose)
    echo "bash /run/rjb/setup.sh && claude -p \"\$(cat \"\$1\")\" $FLAGS" > "$PUB/start.sh"
    echo "bash /run/rjb/setup.sh && claude -p \"\$1\" --continue $FLAGS" > "$PUB/resume.sh"
    TRANSCRIPT=transcript.jsonl
    ;;

  codex)
    case "${RJB_AUTH:=subscription}" in
      subscription) PERSONAL_AUTH=${RJB_CODEX_AUTH:-$HOME/.codex/auth.json} ;;
      api) pass_secret CODEX_API_KEY "${CODEX_API_KEY:-${OPENAI_API_KEY:-}}" ;;
      *) die "Codex requires RJB_AUTH=subscription or api" ;;
    esac
    MODEL=${MODEL:-gpt-6.3-astra}
    cat > "$PUB/codex-config.toml" <<EOF
project_doc_max_bytes = 0
model = "$MODEL"
model_reasoning_effort = "$EFFORT"
check_for_update_on_startup = false
web_search = "disabled"
approval_policy = "never"
sandbox_mode = "danger-full-access"

[agents]
enabled = false

[features]
multi_agent_v2 = false
apps = false
plugins = false
remote_plugin = false
browser_use = false
browser_use_external = false
computer_use = false
in_app_browser = false
image_generation = false
code_mode_host = true
skill_search = false
tool_suggest = false
hooks = false
memories = false
goals = false

[skills]
include_instructions = false

[skills.bundled]
enabled = false

[analytics]
enabled = false

[feedback]
enabled = false
EOF
    # The config is the runner's copy, and Codex reads no AGENTS.md files: project docs are
    # off (project_doc_max_bytes = 0), and setup.sh empties ~/.codex except sessions, which
    # clears the user-level AGENTS.md, rules, skills, prompts, memories, hooks and state files.
    printf '%s\n' 'set -e' 'mkdir -p ~/.codex' \
      'find ~/.codex -mindepth 1 -maxdepth 1 ! -name sessions -exec rm -rf {} +' \
      'cp /run/rjb/codex-config.toml ~/.codex/config.toml' > "$PUB/setup.sh"
    if [ -n "$PERSONAL_AUTH" ] || [ -n "${RJB_CODEX_HOST:-}" ]; then
        host=${RJB_CODEX_HOST:-$(dirname "$AGENT_BIN")/codex-code-mode-host-x86_64-unknown-linux-musl}
        [ -x "$host" ] || die "set RJB_CODEX_HOST to the matching codex-code-mode-host binary"
        DOCKER+=(-v "$host:/usr/local/bin/codex-code-mode-host:ro")
    else
        sed -i 's/^code_mode_host = true/code_mode_host = false/' "$PUB/codex-config.toml"
    fi
    if [ -n "$PERSONAL_AUTH" ]; then
        echo 'install -m 600 /run/rjb/login ~/.codex/auth.json' >> "$PUB/setup.sh"
    fi
    FLAGS="--skip-git-repo-check --json --dangerously-bypass-approvals-and-sandbox"
    echo "bash /run/rjb/setup.sh && codex exec $FLAGS -C /home/rjb/work \"\$(cat \"\$1\")\" </dev/null" > "$PUB/start.sh"
    echo "bash /run/rjb/setup.sh && codex exec resume --last $FLAGS \"\$1\" </dev/null" > "$PUB/resume.sh"
    TRANSCRIPT=transcript.jsonl
    ;;

  agy)
    [ "${RJB_AUTH:=subscription}" = subscription ] || die "agy requires subscription login"
    [ -n "${MODEL:-}" ] || die "set MODEL to an ID from agy models"
    PERSONAL_AUTH=${RJB_AGY_TOKEN:-$HOME/.gemini/antigravity-cli/antigravity-oauth-token}
    cat > "$PUB/hooks.json" <<'EOF'
{
  "rjbench": {
    "enabled": true,
    "PreToolUse": [{
      "matcher": "search_web|read_url_content|.*browser.*|.*subagent.*|send_message|manage_inbox|schedule|run_workflow|swarm|call_mcp_tool|read_resource|list_resources|list_plugin_accounts|search_marketplace",
      "hooks": [{
        "type": "command",
        "command": "echo '{\"decision\":\"deny\",\"reason\":\"RJBench forbids web access, delegation and external workflows.\"}'"
      }]
    }]
  }
}
EOF
    cat > "$PUB/setup.sh" <<'EOF'
set -e
dir=$HOME/.gemini/antigravity-cli
mkdir -p "$dir" "$HOME/.gemini/config"
ln -sfn /run/rjb/hooks.json "$HOME/.gemini/config/hooks.json"
if [ ! -f "$dir/antigravity-oauth-token" ]; then
  install -m 600 /run/rjb/login "$dir/antigravity-oauth-token"
  agy login --status >/dev/null
fi
EOF
    FLAGS="--disable-slash-commands --dangerously-skip-permissions --output-format stream-json $(q --model "$MODEL" --effort "$EFFORT")"
    echo "bash /run/rjb/setup.sh && agy $FLAGS --print \"\$(cat \"\$1\")\" </dev/null" > "$PUB/start.sh"
    echo "bash /run/rjb/setup.sh && agy $FLAGS --continue --print \"\$1\" </dev/null" > "$PUB/resume.sh"
    TRANSCRIPT=transcript.jsonl
    ;;

esac

# The agent's own session files (Claude Code's projects, Codex's sessions) go to the trial's
# agent-state folder, so a session can be resumed in a new container.
case "$AGENT" in
  claude) echo 'if [ -d ~/agent-state ]; then mkdir -p ~/agent-state/claude-projects ~/.claude && ln -sfn ~/agent-state/claude-projects ~/.claude/projects; fi' >> "$PUB/setup.sh" ;;
  codex) echo 'if [ -d ~/agent-state ]; then mkdir -p ~/agent-state/codex-sessions ~/.codex && ln -sfn ~/agent-state/codex-sessions ~/.codex/sessions; fi' >> "$PUB/setup.sh" ;;
esac

# agent.sh <prompt file> <task file> <resumes>: run the agent, then resume it whenever it stops
# while more than a minute is left on the toolkit's clock, with a message giving its status. A
# session that ends with an error is retried after a wait that doubles from RJB_RETRY_WAIT
# (default 60 s) up to 15 minutes; retries do not count against <resumes>.
cat > "$PUB/agent.sh" <<'EOF'
prompt=$1 task=$2 max=$3
wait_s=${RJB_RETRY_WAIT:-60} n=0 retries=0 had_session=0
run() {
  local started=$(date +%s)
  bash "$@"
  code=$?
  ran=$(( $(date +%s) - started ))
  if [ "$code" = 0 ] || [ "$ran" -ge 60 ]; then had_session=1; rm -f /tmp/rjb-outage; fi
  if [ "$ran" -ge 600 ]; then wait_s=${RJB_RETRY_WAIT:-60}; fi
}
status() {   # sets left (seconds) and message
  if [ "${task##*/}" = suite.json ]; then
    python /opt/rjbench/harness/suite.py --suite "$task" status > /tmp/rjb-status.json 2>/dev/null || return 1
  else
    python /opt/rjbench/harness/tas.py --task "$task" status > /tmp/rjb-status.json 2>/dev/null || return 1
  fi
  read -r left message < <(python - /tmp/rjb-status.json <<'PY'
import json, math, sys
st = json.load(open(sys.argv[1]))
left = st["clock"]["remaining_s"]
if "points" in st:      # a suite
    maps = ", ".join(f"{m['map']} {m['points']} of {m['jumps']}" for m in st["maps"])
    print(int(left if left is not None else -1),
          f"The time limit has not been reached: about {math.ceil(max(left or 0, 0) / 60)} minutes are left."
          f" Points: {st['points']} of {st['points_total']} jumps completed ({maps})."
          " This message only reports status. Your files in /home/rjb/work are as you left them."
          " Keep working on the suite and keep completing jumps until the time runs out.")
    sys.exit()


def result(r, age):
    if r is None:
        return "none yet"
    if r["finished"]:
        text = f"{r['ticks']:,} ticks (finished)"
    else:
        text = f"not finished, {100 * r['course_fraction']:.1f}% along the course line"
        if "stages" in r:
            text += f", stage {min(r['stages_done'] + 1, r['stages'])} of {r['stages']}"
    if age:
        text += f", set {round(r['seconds_ago'] / 60)} minutes ago"
    return text


plateau = st.get("plateau")
plateau_text = (f" The trial ends early if {max(0, round(plateau['left_s'] / 60))} more minutes pass"
                " without a new best full run from the start.") if plateau else ""
print(int(left if left is not None else -1),
      f"The time limit has not been reached: about {math.ceil(max(left or 0, 0) / 60)} minutes are left."
      f" Best official result: {result(st['best_official'], False)}."
      f" Best full run from the start, simulated or submitted: {result(st['best_full_run'], True)}."
      f"{plateau_text} This message only reports status. Your files in /home/rjb/work are as you"
      " left them. Keep working on the task and keep improving your best official result until"
      " the time runs out.")
PY
)
}
if [ -n "${RJB_RESUME_FIRST:-}" ]; then
  had_session=1
  run /run/rjb/resume.sh "$(cat "$prompt")"
else
  run /run/rjb/start.sh "$prompt"
fi
while status && [ "${left:--1}" -gt 60 ]; do
  if [ "$code" != 0 ]; then
    pause=$(( wait_s < left - 60 ? wait_s : left - 60 ))
    retries=$((retries + 1))
    touch /tmp/rjb-outage    # the plateau watcher does not count this time
    echo "{\"type\":\"rjb_retry\",\"n\":$retries,\"time\":$(date +%s),\"wait_s\":$pause,\"previous_exit\":$code,\"session_s\":$ran}"
    sleep "$pause"
    wait_s=$(( wait_s * 2 < 900 ? wait_s * 2 : 900 ))
    status && [ "${left:--1}" -gt 60 ] || break
    if [ "$had_session" = 1 ]; then
      run /run/rjb/resume.sh "Your last session ended with an error (exit code $code), so it is resumed after a wait of $pause s. $message"
    else
      run /run/rjb/start.sh "$prompt"
    fi
  else
    [ "$n" -lt "$max" ] || break
    n=$((n + 1))
    echo "{\"type\":\"rjb_resume\",\"n\":$n,\"time\":$(date +%s),\"remaining_s\":$left,\"previous_exit\":$code}"
    run /run/rjb/resume.sh "$message"
  fi
done
exit $code
EOF

# A trial records its agent in agent.json: AGENT, MODEL, EFFORT, and the version (from
# --version, run with an empty home) and sha256 of AGENT_BIN, so a revive can check that it runs
# the same agent. agent_id reads the binary's version and sha256; agent_json <file> writes the
# record, and agent_json --compare <file> prints each recorded value that differs from the
# current one.
agent_id() {
  AGENT_SHA256=$(sha256sum "$AGENT_BIN" | cut -d' ' -f1)
  mkdir -p "$SECRETS/home"
  AGENT_VERSION=$(env -u CODEX_API_KEY -u OPENAI_API_KEY -u ANTHROPIC_API_KEY -u CLAUDE_CODE_OAUTH_TOKEN HOME=$SECRETS/home timeout 60 "$AGENT_BIN" --version </dev/null 2>/dev/null | head -1) || true
}
agent_json() {
  python3 -I - "$@" "$RJB_AUTH" "$AGENT" "$MODEL" "$EFFORT" "$AGENT_VERSION" "$AGENT_SHA256" "$IMAGE" "${IMAGE_ID:-}" <<'PY'
import json, sys
args = sys.argv[1:]
compare = args[0] == "--compare"
path, login, agent, model, effort, version, sha256, image, image_id = args[1:] if compare else args
current = {"agent": agent, "model": model, "effort": effort, "version": version.strip(), "sha256": sha256,
           "image": image, "image_id": image_id}
if login:
    current["login"] = login
if not compare:
    with open(path, "w") as f:
        f.write(json.dumps(current, indent=1) + "\n")
    sys.exit()
recorded = json.load(open(path))
# Normalize the login marker from trials created before explicit auth selection.
if recorded.get("login") == "personal":
    recorded["login"] = "subscription"
elif "login" not in recorded and recorded["agent"] == "claude":
    recorded["login"] = "api"
for key, name in (("login", "login"), ("agent", "AGENT"), ("model", "MODEL"), ("effort", "EFFORT"), ("sha256", "AGENT_BIN sha256")):
    if recorded.get(key) != current.get(key):
        was, now = recorded.get(key), current.get(key)
        if key == "sha256":
            was = f"{was} (version {recorded.get('version') or 'unknown'})"
            now = f"{now} (version {current['version'] or 'unknown'})"
        print(f"  {name}: recorded {was}, current {now}")
PY
}

# The image's harness scores a trial, so a trial keeps one image: agent.json records $IMAGE and its
# image ID at the start, and image_check <agent.json> stops the script when $IMAGE has another
# image ID. A record without one gives a warning.
image_id() { docker image inspect -f '{{.Id}}' "$IMAGE" 2>/dev/null; }
image_check() {
  local recorded current
  current=$(image_id) || die "there is no image $IMAGE"
  recorded=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1])).get("image_id") or "")' "$1") \
    || die "could not read $1"
  if [ -z "$recorded" ]; then
    echo "run_trial.sh: warning: $1 records no image ID, so the image could not be checked;" \
      "use the image the trial started with" >&2
  elif [ "$recorded" != "$current" ]; then
    die "image $IMAGE is $current, but the trial started with $recorded (agent.json); set IMAGE to that image"
  fi
}

# A revive checks its trial folder and agent before any credentials are fetched.
if [ "${1:-}" = revive ]; then
  [ $# -eq 2 ] || die "usage: run_trial.sh revive <trial dir>"
  { [ -f "$2/task.json" ] || [ -f "$2/suite/suite.json" ]; } && [ -f "$2/prompt.md" ] \
    && [ -d "$2/results/toolkit" ] || die "not a trial folder: $2"
  agent_id
  if [ -f "$2/agent.json" ]; then
    DIFF=$(agent_json --compare "$2/agent.json") || die "could not read $2/agent.json"
    [ -z "$DIFF" ] || die "the agent differs from the one recorded in $2/agent.json:
$DIFF
Revive with the AGENT, MODEL, EFFORT and AGENT_BIN the trial started with."
    image_check "$2/agent.json"
  else
    echo "run_trial.sh: warning: $2 has no agent.json, so its agent and image could not be checked;" \
      "revive it with the AGENT, MODEL, EFFORT, AGENT_BIN and IMAGE it started with" >&2
  fi
fi

if [ -n "${PERSONAL_AUTH:-}" ]; then
  [ -s "$PERSONAL_AUTH" ] || die "missing $AGENT login file; sign in first"
  python3 -I - "$AGENT" "$PERSONAL_AUTH" "$PUB/login" >> "$SECRETS/redact" <<'PYAUTH'
import json, pathlib, sys
agent, source, target = sys.argv[1:]
raw = pathlib.Path(source).read_bytes()
if agent == "codex":
    auth = json.loads(raw)
    if auth.get("auth_mode") != "chatgpt" or not auth.get("tokens", {}).get("access_token"):
        raise SystemExit("Expected a ChatGPT login")
    # Never rotate the desktop's refresh token from a disposable container.
    auth["tokens"]["refresh_token"] = ""
    auth.pop("OPENAI_API_KEY", None)
    raw = json.dumps(auth).encode()
def redact(obj):
    if isinstance(obj, dict):
        for value in obj.values():
            redact(value)
    elif isinstance(obj, list):
        for value in obj:
            redact(value)
    elif isinstance(obj, str):
        print(obj)
try:
    redact(json.loads(raw))
except (ValueError, UnicodeError):
    print(raw.decode(errors="ignore"))
pathlib.Path(target).write_bytes(raw)
PYAUTH
fi

# The plateau watcher runs in the container beside the agent:
#   plateau.py <toolkit folder> <patience s> <grace s> <agent pid>
cat > "$PUB/plateau.py" <<'PY'
import json, os, signal, sys, time
toolkit, patience, grace, agent = sys.argv[1], float(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
# After a revive: times before paused_at are shifted by credit_s, the length of the outage.
credit_s, paused_at = (float(sys.argv[5]), float(sys.argv[6])) if len(sys.argv) > 6 else (0.0, 0.0)
credited = lambda t: t + credit_s if t < paused_at else t
ledger_path = os.path.join(toolkit, "ledger.json")
runs_path = os.path.join(toolkit, "runs.jsonl")


def read_ledger():
    for _ in range(20):        # the toolkit rewrites the ledger in place; retry a partial read
        try:
            with open(ledger_path) as f:
                return json.load(f)
        except ValueError:
            time.sleep(0.25)
    raise RuntimeError("cannot read the ledger")


def alive():
    try:
        os.kill(agent, 0)
        return True
    except OSError:
        return False


def set_ledger(field, value):
    # A submission or simulation finishing now can rewrite the ledger with the old value, so
    # keep setting it until it holds.
    stable, deadline = 0, time.time() + 60
    while stable < 3 and time.time() < deadline:
        ledger = read_ledger()
        if ledger.get(field) != value:
            ledger[field] = value
            with open(ledger_path + ".plateau", "w") as f:
                json.dump(ledger, f, indent=2)
            os.replace(ledger_path + ".plateau", ledger_path)
            stable = 0
        else:
            stable += 1
        time.sleep(1)


started = read_ledger()["started_at"]
best, improved_at, offset = None, credited(started), 0
last = time.time()
while alive():
    time.sleep(15)
    if os.path.exists("/tmp/rjb-outage"):     # the agent is waiting out an API error
        improved_at += time.time() - last
    last = time.time()
    if os.path.exists(runs_path):
        with open(runs_path, "rb") as f:
            f.seek(offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break          # still being written; read it next time
                offset += len(line)
                entry = json.loads(line)
                full_run = entry.get("kind") == "simulate" or (
                    entry.get("kind") == "submit" and entry.get("valid"))
                if not full_run:
                    continue       # probes start elsewhere, so their progress is not comparable
                if entry.get("finished") and entry.get("ticks") is not None:
                    key = (1, -entry["ticks"])
                else:
                    key = (0, entry.get("course_units") or 0.0)
                if best is None or key > best:
                    best, improved_at = key, credited(entry["time"])
                    if credit_s and entry["time"] >= paused_at and read_ledger().get("plateau_base_s"):
                        set_ledger("plateau_s", read_ledger()["plateau_base_s"])
    now = time.time()
    limit = read_ledger().get("time_limit_s")
    if limit is not None and now - started >= limit:
        break
    if now - improved_at < patience:
        continue
    # Record the stop, then close the toolkit as the time limit would.
    new_limit = round(now - started, 1)
    best_text = None if best is None else (
        f"finished in {-best[1]} ticks" if best[0] else f"{best[1]} course units")
    print(json.dumps({"type": "rjb_plateau", "time": int(now), "time_limit_s": new_limit,
                      "patience_s": patience, "best": best_text}), flush=True)
    set_ledger("time_limit_s", new_limit)
    time.sleep(grace)
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not alive():
            break
        os.kill(agent, sig)
        time.sleep(10)
    break
PY

summarize() {   # print the agent's settings and final report from its transcript
  python3 -I - "$AGENT" "$1" "$SECRETS/redact" <<'PY'
import json, re, sys
agent, path, secrets = sys.argv[1:]
text = open(path, errors="replace").read()
for value in open(secrets):
    value = value.strip()
    if len(value) >= 16:
        text = text.replace(value, "[REDACTED]").replace(value.replace("/", r"\/"), "[REDACTED]")
events = []
for line in text.splitlines():
    try:
        events.append(json.loads(line))
    except ValueError:
        pass
if agent == "claude":
    init = next((e for e in events if e.get("type") == "system" and e.get("subtype") == "init"), {})
    print("model:", init.get("model"), "| tools:", ",".join(init.get("tools", [])),
          "| mcp servers:", len(init.get("mcp_servers", [])))
    results = [e for e in events if e.get("type") == "result"]
    if results:
        print("sessions:", len(results), "| last:", results[-1].get("subtype"), "| turns:",
              sum(e.get("num_turns") or 0 for e in results), "| seconds:",
              round(sum(e.get("duration_ms") or 0 for e in results) / 1000), "| cost USD:",
              round(sum(e.get("total_cost_usd") or 0 for e in results), 2))
        print(results[-1].get("result", ""))
elif agent == "codex":
    usage, last, errors = {}, "", []
    for e in events:
        if e.get("type") == "turn.completed":
            for k, v in e.get("usage", {}).items():
                usage[k] = usage.get(k, 0) + v
        item = e.get("item", {})
        if e.get("type") == "item.completed" and item.get("type") == "agent_message":
            last = item.get("text", "")
        if e.get("type") in ("error", "turn.failed") or item.get("type") == "error":
            errors.append(json.dumps(e)[:300])
    print("usage:", usage)
    for err in errors[-3:]:
        print("error:", err)
    if path.split("/")[-1].startswith("smoke."):
        for e in events:
            item = e.get("item", {})
            if e.get("type") == "item.completed" and item.get("type") == "agent_message":
                print(item.get("text", ""))
    else:
        print(last)
elif agent == "agy" and any(e.get("event") == "result" for e in events):
    results = [e["result"] for e in events if e.get("event") == "result"]
    for result in results:
        print(result.get("status"), result.get("error") or result.get("response", "").strip())
    if path.split("/")[-1].startswith("smoke.") and (
        len(results) != 2 or not results[0].get("conversation_id")
        or results[0]["conversation_id"] != results[1].get("conversation_id")
        or any(r.get("status") != "SUCCESS" for r in results)
    ):
        sys.exit("Antigravity did not complete two turns in the same conversation")
else:
    clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    print("\n".join(l for l in clean.splitlines() if not l.startswith('{"type":"rjb_'))[-6000:])
PY
}

case "${1:-}" in
  calibrate)
    [ "$AGENT" = codex ] || die "calibrate requires AGENT=codex"
    agent_id
    IMAGE_ID=$(docker image inspect "$IMAGE" --format '{{.Id}}')
    agent_json "$PUB/agent.json"
    cp "$RUNNER/diagnostic.py" "$PUB/diagnostic.py"
    publish
    "${DOCKER[@]}" --cpuset-cpus "${CPUSET:-0-2}" "$IMAGE" bash -c '
      set -e
      bash /run/rjb/setup.sh
      mkdir -p /home/rjb/work
      cd /home/rjb/work
      python /run/rjb/diagnostic.py provider'
    ;;

  smoke)
    smoke_command=""
    if [ -n "$PERSONAL_AUTH" ]; then
      smoke_command="Use the shell to run touch /tmp/rjb-smoke-ok. "
    fi
    echo "${smoke_command}List the exact names of every tool you can call, comma-separated, then reply ok." \
      > "$PUB/prompt.md"
    OUT=$SECRETS/smoke.$TRANSCRIPT
    smoke_status=0
    publish
    "${DOCKER[@]}" "$IMAGE" bash -c 'bash /run/rjb/setup.sh && mkdir -p /home/rjb/work && cd /home/rjb/work &&
        bash /run/rjb/start.sh /run/rjb/prompt.md &&
        { [ ! -f /run/rjb/login ] || test -f /tmp/rjb-smoke-ok; } &&
        bash /run/rjb/resume.sh "Reply with the single word: resumed"' > "$OUT" 2>&1 || smoke_status=$?
    summarize "$OUT"
    exit "$smoke_status"
    ;;

  trial|suite|revive)
  MODE=$1 RUN_MODE=fresh RESUME_FIRST="" CREDIT_S=0 PAUSED_AT=0 RUN_S=0 KIND=task
  [ "$MODE" = suite ] && KIND=suite
  if [ "$MODE" = revive ]; then
    [ -f "$2/suite/suite.json" ] && KIND=suite
    TRIAL=$(cd "$2" && pwd)
    RUN_ID=$(basename "$TRIAL") TASK=$TRIAL/task.json RUN_MODE=revive
    [ "$KIND" = suite ] && TASK=$TRIAL/suite/suite.json
    mkdir -p "$TRIAL/agent-state"
    TRANSCRIPT=$(basename "$(ls "$TRIAL"/transcript.* | head -1)")
    [ -z "$(docker ps -q --filter "name=^rjb-$RUN_ID-")" ] || die "the trial is still running"
    # A trial whose machine stopped never handed its files back to the host user.
    docker run --rm --user root --entrypoint chown -v "$TRIAL:/trial" "$IMAGE" \
      -R "$(id -u):$(id -g)" /trial/work /trial/results /trial/agent-state >/dev/null 2>&1 || true
    HAS_SESSION=$([ -n "$(find "$TRIAL/agent-state" -type f -print -quit 2>/dev/null)" ] && echo 1 || echo 0)
    read -r LIMIT_S TOOLKIT_NAME PLATEAU_S RESUMES RUN_S CREDIT_S PAUSED_AT < <(python3 -I - "$TRIAL" "$TRANSCRIPT" "$RESUMES" "$HAS_SESSION" "$KIND" <<'PY'
import glob, json, os, sys, time
trial, transcript, resumes, has_session, kind = sys.argv[1:]
if kind == "suite":     # the toolkits of all jumps share one clock
    index = json.load(open(f"{trial}/suite/suite.json"))
    tasks = [json.load(open(f"{trial}/suite/{j['task']}")) for m in index["maps"] for j in m["jumps"]]
    names = [f"{t['name']}__{t['run']}" for t in tasks]
    name = "suite"
else:
    task = json.load(open(f"{trial}/task.json"))
    name = f"{task.get('name', task['run'])}__{task['run']}"
    names = [name]
ledger_paths = [f"{trial}/results/toolkit/{n}/ledger.json" for n in names]
ledger_path = ledger_paths[0]
ledger = json.load(open(ledger_path))
events = []
for line in open(f"{trial}/{transcript}", errors="replace"):
    if line.startswith('{"type":"rjb_') or line.startswith('{"type": "rjb_'):
        try:
            events.append(json.loads(line))
        except ValueError:
            pass
starts = [i for i, e in enumerate(events) if e["type"] in ("rjb_clock_started", "rjb_revive")]
if not starts:
    sys.exit("the trial never started")
if any(e["type"] == "rjb_plateau" for e in events):
    sys.exit("the trial was ended by its plateau stop; it is not revived")
exits = [i for i in range(starts[-1], len(events)) if events[i]["type"] == "rjb_exit"]
lost = None
if exits:
    # The outage starts with the trailing run of resumes and retries that followed failed sessions.
    paused_at = events[exits[-1]]["time"]
    reason = "its session ended with an error"
    for e in reversed(events[:exits[-1]]):
        if e["type"] in ("rjb_resume", "rjb_retry") and e.get("previous_exit", 0) != 0:
            paused_at, reason = e["time"], "the model's API was unavailable"
        elif e["type"] in ("rjb_resume", "rjb_retry", "rjb_revive", "rjb_clock_started"):
            break
else:
    # No exit record: the machine or the container stopped while the agent ran. The trial
    # stopped at its last recorded activity.
    marks = [os.path.getmtime(f"{trial}/{transcript}")]
    for log in [f"{n}/{f}" for n in names for f in ("runs.jsonl", "tools.jsonl")]:
        path = f"{trial}/results/toolkit/{log}"
        if os.path.exists(path):
            lines = open(path, errors="replace").read().splitlines()
            if lines:
                try:
                    marks.append(json.loads(lines[-1])["time"])
                except (ValueError, KeyError):
                    pass
    paused_at, reason = max(marks), "the machine running it stopped"
    lost = {"type": "rjb_lost", "time": int(paused_at), "note": "no exit record; the trial stopped at its last activity"}
now = time.time()
left = ledger["started_at"] + ledger["time_limit_s"] - paused_at
grant = float(os.environ.get("REVIVE_GRANT_S") or 0)
if grant:
    # Time given back for a stretch the model API refused requests (rate limits or throttling):
    # the trial resumes with that much time, however it ended.
    left = grant
if left <= 120:
    sys.exit(f"only {left:.0f} s were left when the trial stopped")
credit = now - paused_at
new_limit = round(now - ledger["started_at"] + left, 1)
ledger["time_limit_s"] = new_limit
patience = ledger.get("plateau_base_s") or ledger.get("plateau_s") or 0
if patience:
    # Bests set before the outage get its length back; the watcher restores the window at the
    # first new best.
    ledger["plateau_base_s"] = patience
    ledger["plateau_s"] = round(patience + credit, 1)
for path in ledger_paths:
    other = json.load(open(path))
    for key in ("time_limit_s", "plateau_base_s", "plateau_s"):
        if key in ledger:
            other[key] = ledger[key]
    with open(path + ".revive", "w") as f:
        json.dump(other, f, indent=2)
    os.replace(path + ".revive", path)
n = sum(1 for e in events if e["type"] == "rjb_revive") + 1
with open(f"{trial}/{transcript}", "a") as f:
    if lost:
        f.write(json.dumps(lost) + "\n")
    f.write(json.dumps({"type": "rjb_revive", "n": n, "time": int(now), "paused_at": int(paused_at),
                        "outage_s": round(credit), "remaining_s": round(left),
                        "time_limit_s": new_limit}) + "\n")


def words(seconds):
    hours, rest = divmod(int(seconds), 3600)
    minutes = rest // 60
    return " ".join(f"{v} {u}" + ("s" if v != 1 else "") for v, u in ((hours, "hour"), (minutes, "minute")) if v) or "less than a minute"


where = "suite.py status" if kind == "suite" else "tk.task_info()"
stopped = (f"Resumed trial: this trial stopped at {time.strftime('%H:%M UTC', time.gmtime(paused_at))} because "
           f"{reason}, and it resumes now. The time it was stopped has been added back to your clock: "
           f"about {words(left)} are left, and {where} shows the exact time. ")
if grant:
    stopped = (f"Resumed trial: while this trial ran, the model API refused requests for about {words(grant)} "
               f"(rate limits), and that time is given back now: about {words(left)} are left, and {where} "
               f"shows the exact time. ")
carry_on = ("Keep working on the suite and keep completing jumps until the time runs out." if kind == "suite"
            else "Keep working on the task and keep improving your best official result until the time runs out.")
if has_session == "1":
    note = (stopped + "This message only reports status. Your files in /home/rjb/work and your official "
            "results so far are as you left them. " + carry_on + "\n")
else:
    note = (stopped + "Your earlier conversation could not be restored. Your files in /home/rjb/work, "
            "including any notes you kept there, are as you left them, and your official results so far "
            "stand. The original instructions follow; where they give the time limit, the time left above "
            "applies.\n\n" + open(f"{trial}/prompt.md").read())
open(f"{trial}/prompt-revive-{n}.md", "w").write(note)
resumes_n = 10 + 2 * int(left) // 3600 if resumes == "auto" else int(resumes)
print(new_limit, name, int(patience), resumes_n, int(left), int(credit), int(paused_at), n)
PY
) || true
    [ -n "${TOOLKIT_NAME:-}" ] || { TRIAL=""; die "could not prepare the revive"; }
    REVIVE_N=$(ls "$TRIAL"/prompt-revive-*.md | sed 's/.*-\([0-9]*\)\.md/\1/' | sort -n | tail -1)
    cat "$TRIAL/prompt-revive-$REVIVE_N.md" > "$PUB/prompt.md"
    LIMIT=$LIMIT_S
    [ "$HAS_SESSION" = 1 ] && RESUME_FIRST=1
  else
    [ $# -eq 4 ] || die "usage: run_trial.sh $MODE <$([ "$KIND" = suite ] && echo "suite file" || echo task.json)> <time limit> <trial dir>"
    TASK=$2 LIMIT=$3
    if [ "$KIND" = suite ]; then
      [ -z "${PLATEAU:-}" ] || die "a suite trial has no plateau stop; unset PLATEAU"
      docker run --rm --entrypoint test "$IMAGE" -f "/opt/rjbench/$TASK" \
        || die "image $IMAGE has no suite file $TASK (give its path in the image, such as suites/completion.json)"
    else
      [ -f "$TASK" ] || die "no task file: $TASK"
    fi
    RUN_ID=$(basename "$4")
    [[ $RUN_ID =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]] || die "trial dir name must start with a letter or digit and use only letters, digits, _ . -"
    agent_id
    IMAGE_ID=$(image_id) || die "there is no image $IMAGE"
    mkdir -p "$(dirname "$4")"
    mkdir -m 700 "$4" || die "trial dir already exists: $4"
    TRIAL=$(cd "$4" && pwd)
    mkdir "$TRIAL/work" "$TRIAL/results" "$TRIAL/agent-state"
    agent_json "$TRIAL/agent.json" || { rm -rf "$TRIAL"; TRIAL=""; die "could not write agent.json"; }
    if [ -n "${SEED_WORK:-}" ]; then
      [ -d "$SEED_WORK" ] || { rm -rf "$TRIAL"; TRIAL=""; die "SEED_WORK is not a folder: $SEED_WORK"; }
      cp -R "$SEED_WORK"/. "$TRIAL/work"/
    fi
    if [ "$KIND" = suite ]; then
      # One task file per jump, each with the trial's run id, built by the image's own harness.
      docker run --rm --network none --user root -v "$TRIAL:/trial" --entrypoint sh "$IMAGE" -c '
          /home/rjb/venv/bin/python harness/suite.py build "$1" /trial/suite --run "$2" > /dev/null \
            && chown -R "$3" /trial/suite' _ "$TASK" "$RUN_ID" "$(id -u):$(id -g)" \
        || { rm -rf "$TRIAL"; TRIAL=""; die "could not build the suite $TASK with image $IMAGE"; }
      TASK_IN=$TRIAL/suite/suite.json TEMPLATE=$RUNNER/prompt_completion.md
    else
      TASK_IN=$TASK TEMPLATE=$RUNNER/prompt.md
    fi

    # The task copy, with its own run id, and the prompt filled in for it.
    read -r LIMIT_S TOOLKIT_NAME PLATEAU_S RESUMES < <(python3 -I - "$TASK_IN" "$LIMIT" "$RUN_ID" \
        "$TEMPLATE" "$TRIAL" "${PLATEAU:-}" "$RESUMES" "${CPUSET:-}" "${CPUS:-}" "$(nproc)" "$KIND" <<'PY'
import json, re, string, sys
task_path, limit, run_id, template, trial, plateau, resumes, cpuset, cpus, host, kind = sys.argv[1:]


def duration(text, what):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", text.strip())
    if not m:
        sys.exit(f"{what} must look like 300, 300s, 5m or 8h, not {text!r}")
    seconds = round(float(m[1]) * {"": 1, "s": 1, "m": 60, "h": 3600}[m[2]])
    if seconds <= 0:
        sys.exit(f"{what} must be positive")
    return seconds


def words(seconds):
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return " ".join(f"{n} {unit}" + ("s" if n != 1 else "")
                    for n, unit in ((hours, "hour"), (minutes, "minute"), (secs, "second")) if n)


seconds = duration(limit, "time limit")
plateau_s = duration(plateau, "PLATEAU") if plateau.strip() else 0
resumes_n = 10 + 2 * seconds // 3600 if resumes == "auto" else int(resumes)

if kind == "suite":
    task = json.load(open(task_path))       # the index of the suite
    counts = [f"{m['map']} ({len(m['jumps'])} jumps)" for m in task["maps"]]
    total, plural = task["points_total"], "s" if len(counts) != 1 else ""
    maps = (f"It has {total} jumps on {len(counts)} map{plural}: "
            + (", ".join(counts[:-1]) + " and " + counts[-1] if len(counts) > 1 else counts[0]) + ".")
    stages = ""
    end_zone = ("enters one of the jump's end zones" if task.get("scoring") == "completion"
                else "enters the jump's end zone")
else:
    task = json.load(open(task_path))
    task["run"] = run_id
    for path in (f"{trial}/work/task.json", f"{trial}/task.json"):
        json.dump(task, open(path, "w"), indent=1)
    maps = ""
    stages = (" The task is a list of stages played in order: a stage counts when the bot enters"
              " its end zone, and only the current stage earns progress.") if task.get("stages") else ""
    end_zone = ""
description = task["description"].strip()
if not description.endswith("."):
    description += "."
plateau_text = (f" The trial also ends early, in the same way, if {words(plateau_s)} pass without a new"
                " best full run from the start, simulated or submitted; the count begins when the"
                " clock starts. Probes from other starting states do not count towards this."
                ) if plateau_s else ""
pinned = sum(int(b) - int(a) + 1 if b else 1
             for a, b in re.findall(r"(\d+)(?:-(\d+))?", cpuset)) if cpuset else 0
if pinned and cpus and float(cpus) < pinned:
    compute = (f" Your container has {pinned} CPU cores and may use {float(cpus):g} cores' worth of"
               f" time; nproc reports {pinned}, while os.cpu_count() reports the host's {host}.")
elif pinned:
    compute = (f" Your container has {pinned} CPU core{'s' if pinned != 1 else ''}: nproc reports"
               f" {pinned}, while os.cpu_count() reports the host's {host}.")
elif cpus:
    compute = (f" Your container may use {float(cpus):g} CPU cores' worth of time, while nproc and"
               f" os.cpu_count() report the host's {host}.")
else:
    compute = ""
prompt = string.Template(open(template).read()).substitute(compute=compute,
    description=description, time_limit=words(seconds), stages=stages, plateau=plateau_text,
    maps=maps, points_total=task.get("points_total", ""), end_zone=end_zone,
    resume=(" If you end your turn before the limit, the session is resumed with a message that"
            " gives the time left and your best results so far; it asks you only to carry on."
            ) if resumes_n else "")
open(f"{trial}/prompt.md", "w").write(prompt)
print(seconds, "suite" if kind == "suite" else f"{task.get('name', run_id)}__{run_id}", plateau_s, resumes_n)
PY
) || true
    [ -n "${TOOLKIT_NAME:-}" ] || { rm -rf "$TRIAL"; TRIAL=""; die "could not prepare the trial"; }
    if [ -n "${SEED_WORK:-}" ]; then
      python3 -I - "$TRIAL/prompt.md" <<'PY'
import sys
path = sys.argv[1]
text = open(path).read()
note = ("Your folder /home/rjb/work starts with the files of an earlier session on these jumps: its code, "
        "notes and results. Use them as you see fit; the official results of that session do not carry over.\n\n")
open(path, "w").write(text.replace("\nRules: ", "\n" + note + "Rules: ", 1))
PY
    fi
    cat "$TRIAL/prompt.md" > "$PUB/prompt.md"
    if [ "$KIND" = task ]; then    # a suite's build has already checked its maps
      BSP=$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["bsp"])' "$TRIAL/task.json")
      docker run --rm --entrypoint test "$IMAGE" -f "/opt/rjbench/$BSP" \
        || { rm -rf "$TRIAL"; TRIAL=""; die "image $IMAGE has no $BSP; build one with this task's map"; }
    fi
    RUN_S=$LIMIT_S
  fi

    # The container runs as rjb (uid 1001), which must own the folders it writes to.
    docker run --rm --user root --entrypoint chown -v "$TRIAL:/trial" "$IMAGE" \
      -R 1001:1001 /trial/work /trial/results /trial/agent-state

    echo "$MODE $RUN_ID: $AGENT, $MODEL at effort $EFFORT, $TASK, $RUN_S s to run," \
      "plateau $([ "$PLATEAU_S" -gt 0 ] && echo "$PLATEAU_S s" || echo off), resumes $RESUMES," \
      "cpus ${CPUS:-unlimited}, cpuset ${CPUSET:-any}, image $IMAGE" >&2
    CONTAINER=rjb-$RUN_ID-$$
    if [ "$KIND" = suite ]; then
      TASK_MOUNT=(-v "$TRIAL/suite:/home/rjb/work/suite:ro") TASK_FILE=/home/rjb/work/suite/suite.json
    else
      TASK_MOUNT=(-v "$TRIAL/task.json:/home/rjb/work/task.json:ro") TASK_FILE=/home/rjb/work/task.json
    fi
    publish
    [ -n "${CPUS:-}" ] && DOCKER+=(--cpus "$CPUS")
    [ -n "${CPUSET:-}" ] && DOCKER+=(--cpuset-cpus "$CPUSET")
    [ "$MODE" = revive ] || (umask 077; : > "$TRIAL/$TRANSCRIPT")
    "${DOCKER[@]}" --name "$CONTAINER" -e RJB_RESUME_FIRST="$RESUME_FIRST" -v "$TRIAL/work:/home/rjb/work" \
      -v "$TRIAL/agent-state:/home/rjb/agent-state" "${TASK_MOUNT[@]}" \
      -v "$TRIAL/results:/opt/rjbench/results" "$IMAGE" bash -c '
        set -e
        limit=$1 grace=$2 plateau=$3 toolkit=$4 resumes=$5 mode=$6 run_s=$7 credit=$8 paused=$9 taskfile=${10}
        bash /run/rjb/setup.sh
        cd /home/rjb/work
        if [ "$mode" = fresh ] && [ "${taskfile##*/}" = suite.json ]; then
          python /opt/rjbench/harness/suite.py --suite "$taskfile" reset --time-limit "$limit" >/dev/null
          echo "{\"type\":\"rjb_clock_started\",\"time\":$(date +%s),\"time_limit_s\":$limit}"
        elif [ "$mode" = fresh ]; then
          python /opt/rjbench/harness/tas.py --task /home/rjb/work/task.json reset --time-limit "$limit" \
            $([ "$plateau" -gt 0 ] && echo --plateau "$plateau") >/dev/null
          echo "{\"type\":\"rjb_clock_started\",\"time\":$(date +%s),\"time_limit_s\":$limit}"
        fi
        harness() { cat /opt/rjbench/harness/*.py /opt/rjbench/tasks/*.json /opt/rjbench/tasks/jumps/*.json \
                      /opt/rjbench/suites/*.json 2>/dev/null | sha256sum | cut -c1-16; }
        before=$(harness)
        code=0 watcher=""
        timeout -k 10 "$(( run_s + grace ))" bash /run/rjb/agent.sh /run/rjb/prompt.md \
          "$taskfile" "$resumes" &
        agent=$!
        if [ "$plateau" -gt 0 ]; then
          python /run/rjb/plateau.py "/opt/rjbench/results/toolkit/$toolkit" "$plateau" "$grace" "$agent" \
            $([ "$mode" = revive ] && echo "$credit" "$paused") &
          watcher=$!
        fi
        wait "$agent" || code=$?
        if [ -n "$watcher" ]; then kill "$watcher" 2>/dev/null || true; fi
        echo "{\"type\":\"rjb_exit\",\"code\":$code,\"time\":$(date +%s),\"harness_before\":\"$before\",\"harness_after\":\"$(harness)\"}"
      ' _ "$LIMIT_S" "$GRACE_S" "$PLATEAU_S" "$TOOLKIT_NAME" "$RESUMES" "$RUN_MODE" "$RUN_S" \
        "$CREDIT_S" "$PAUSED_AT" "$TASK_FILE" >> "$TRIAL/$TRANSCRIPT" 2>&1 &
    wait $! || echo "run_trial.sh: the agent container exited with an error" >&2
    CONTAINER=""

    summarize "$TRIAL/$TRANSCRIPT"
    # Check the clock and score against the transcript's own record of when the clock started.
    python3 -I - "$TRIAL" "$TOOLKIT_NAME" "$LIMIT_S" "$TRANSCRIPT" "$KIND" <<'PY'
import json, os, sys
trial, name, limit, transcript, kind = sys.argv[1], sys.argv[2], float(sys.argv[3]), sys.argv[4], sys.argv[5]
started, exit_event, plateau, resumes, retries, revives = None, None, None, [], [], []
for line in open(os.path.join(trial, transcript), errors="replace"):
    if line.startswith('{"type":"rjb_clock_started"') and started is None:
        started = json.loads(line)["time"]
    if line.startswith('{"type": "rjb_revive"'):
        revives.append(json.loads(line))
        limit, plateau = revives[-1]["time_limit_s"], None
    if line.startswith('{"type":"rjb_exit"'):
        exit_event = json.loads(line)
    if line.startswith('{"type": "rjb_plateau"'):
        plateau = json.loads(line)
    if line.startswith('{"type":"rjb_resume"'):
        resumes.append(json.loads(line))
    if line.startswith('{"type":"rjb_retry"'):
        retries.append(json.loads(line))
if resumes:
    print(f"resumes: {len(resumes)}, first with {resumes[0]['remaining_s'] / 60:.0f} min left, "
          f"last with {resumes[-1]['remaining_s'] / 60:.0f} min left")
else:
    print("resumes: 0")
for r in revives:
    print(f"revived: after {r['outage_s'] / 60:.0f} min without the model, with {r['remaining_s'] / 60:.0f} "
          f"min of the clock left")
if retries:
    print(f"retries after errors: {len(retries)}, waiting {sum(r['wait_s'] for r in retries) / 60:.0f} min in all")
if plateau:
    print(f"plateau: no better full run for {plateau['patience_s']:g} s, so the toolkit closed at "
          f"+{plateau['time_limit_s']:g} s of {limit:g} (best then: {plateau['best']})")
    limit = plateau["time_limit_s"]
toolkit = os.path.join(trial, "results", "toolkit")
if kind == "suite":     # one toolkit folder per jump, all on one clock
    index = json.load(open(os.path.join(trial, "suite", "suite.json")))
    names = []
    for m in index["maps"]:
        for j in m["jumps"]:
            t = json.load(open(os.path.join(trial, "suite", j["task"])))
            names.append(f"{t['name']}__{t['run']}")
else:
    names = [name]
dirs = sorted(os.listdir(toolkit)) if os.path.isdir(toolkit) else []
problems = [] if dirs == sorted(names) else [f"toolkit folders {dirs}, expected {sorted(names)}"]
if exit_event is None:
    problems.append("no exit record: the container was stopped early")
elif exit_event.get("harness_before") != exit_event.get("harness_after"):
    problems.append("the harness or task files changed during the trial")
points = submissions = simulated = 0
for folder in names:
    ledger_path = os.path.join(toolkit, folder, "ledger.json")
    if not os.path.exists(ledger_path):
        problems.append(f"no ledger for {folder}")
        continue
    ledger = json.load(open(ledger_path))
    if ledger.get("time_limit_s") != limit:
        problems.append(f"{folder}: ledger time limit {ledger.get('time_limit_s')}, expected {limit:g}")
    if started is None or abs((ledger.get("started_at") or 0) - started) > 5:
        problems.append(f"{folder}: ledger clock start does not match the transcript")
    # The toolkit checks the clock when a submission starts, so one started just before the
    # limit can finish after it. Those are valid; note them.
    runs = os.path.join(toolkit, folder, "runs.jsonl")
    if os.path.exists(runs) and started:
        for line in open(runs):
            entry = json.loads(line)
            if entry.get("kind") == "submit" and entry.get("time", 0) > started + limit:
                print(f"note: a submission of {folder} finished at +{entry['time'] - started:.0f} s, after "
                      f"the limit; the toolkit accepted it because it started before the limit")
    points += ledger.get("best_official_ticks") is not None
    submissions += ledger.get("submissions") or 0
    simulated += ledger.get("simulated_runs") or 0
    if kind != "suite":
        print("best official: ticks", ledger.get("best_official_ticks"), "| progress",
              ledger.get("best_official_progress"), "| submissions", ledger.get("submissions"),
              "| simulated runs", ledger.get("simulated_runs"))
if kind == "suite":
    print(f"points: {points} of {index['points_total']} | submissions {submissions} | simulated runs {simulated}")
import hashlib, platform
def digest(filename):
    with open(os.path.join(trial, filename), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()
manifest = dict(rjbench_version="1.0", agent=json.load(open(os.path.join(trial, "agent.json"))),
    track=kind, time_limit_s=limit, clock_ok=not problems, revivals=len(revives),
    harness_before=(exit_event or {}).get("harness_before"),
    harness_after=(exit_event or {}).get("harness_after"),
    prompt_sha256=digest("prompt.md"), task_sha256=digest("suite/suite.json" if kind=="suite" else "task.json"),
    cpu=next((line.split(":",1)[1].strip() for line in open("/proc/cpuinfo") if line.startswith("model name")), None),
    cpuset=os.getenv("CPUSET"), cpus=os.getenv("CPUS"), kernel=platform.release(),
    submissions=submissions, simulated_runs=simulated, points_claimed=points if kind=="suite" else None)
with open(os.path.join(trial, "manifest.json"), "w") as f:
    json.dump(manifest, f, indent=2)
print("clock check:", "ok" if not problems else "FAILED: " + "; ".join(problems))
PY
    # Replay the best official inputs twice on a fresh container against the clean task copy, in the
    # image the trial started with.
    if [ -f "$TRIAL/agent.json" ]; then
      image_check "$TRIAL/agent.json"
    else
      echo "run_trial.sh: warning: $TRIAL has no agent.json, so the image could not be checked" >&2
    fi
    python3 -I "$RUNNER/verify.py" "$TRIAL" --record
    ;;

  *)
    sed -n '2,/^# Settings/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac

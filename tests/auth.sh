#!/usr/bin/env bash
# Use the real container setup, with a mock CLI and no outbound network.
set -euo pipefail
cd "$(dirname "$0")/.."
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export RJB_OFFLINE=1 AGENT_BIN="$tmp/mock" RJB_CODEX_AUTH="$tmp/auth.json"
export CODEX_API_KEY=test-codex OPENAI_API_KEY=test-openai
export ANTHROPIC_API_KEY=test-anthropic CLAUDE_CODE_OAUTH_TOKEN=test-subscription
unset RJB_AUTH RJB_CODEX_HOST
echo '{"auth_mode":"chatgpt","tokens":{"access_token":"test-login","refresh_token":"never-forward"}}' > "$RJB_CODEX_AUTH"
cat > "$AGENT_BIN" <<'MOCK'
#!/bin/bash
set -eu
test -z "${OPENAI_API_KEY:-}"
if [[ $0 == */codex ]]; then
  test -z "${ANTHROPIC_API_KEY:-}${CLAUDE_CODE_OAUTH_TOKEN:-}"
  if grep -q 'model = "subscription"' ~/.codex/config.toml; then
    test -z "${CODEX_API_KEY:-}"
    grep -q test-login ~/.codex/auth.json
    if grep -q never-forward ~/.codex/auth.json; then exit 1; fi
    touch /tmp/rjb-smoke-ok
  else
    test ! -e /run/rjb/login
    test ! -e ~/.codex/auth.json
    grep -q "model = \"$CODEX_API_KEY\"" ~/.codex/config.toml
  fi
else
  test -z "${CODEX_API_KEY:-}"
  if [[ "$*" == *"--model subscription"* ]]; then
    test "${CLAUDE_CODE_OAUTH_TOKEN:-}" = test-subscription
    test -z "${ANTHROPIC_API_KEY:-}"
  else
    test "${ANTHROPIC_API_KEY:-}" = test-anthropic
    test -z "${CLAUDE_CODE_OAUTH_TOKEN:-}"
  fi
fi
MOCK
chmod 755 "$AGENT_BIN"
smoke() { bash runner/run_trial.sh smoke; }
AGENT=codex MODEL=subscription RJB_CODEX_HOST=/usr/bin/true smoke
AGENT=codex MODEL=test-codex RJB_AUTH=api smoke
AGENT=codex MODEL=test-openai RJB_AUTH=api CODEX_API_KEY="" smoke
AGENT=claude MODEL=api smoke
AGENT=claude MODEL=subscription RJB_AUTH=subscription smoke
if AGENT=claude RJB_AUTH=subscription CLAUDE_CODE_OAUTH_TOKEN="" smoke; then exit 1; fi
if AGENT=codex RJB_AUTH=api CODEX_API_KEY="" OPENAI_API_KEY="" smoke; then exit 1; fi
echo "Authentication tests passed"

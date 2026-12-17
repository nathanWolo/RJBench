# Agent setup

Set AGENT_BIN to the absolute path of a standalone Linux x86-64 CLI binary readable and executable by container UID 1001. Shell aliases and Windows binaries won't work. Install the provider CLI separately. Set MODEL to a model ID supported by the login and CLI you choose.

## Choose how to authenticate

Pass `--auth subscription` or `--auth api` to `./rjbench run`. The low-level scripts use `RJB_AUTH`. The flag takes precedence. If neither is set, Codex and Antigravity use subscriptions and Claude Code uses the API. The runner passes only the selected credentials to the container. A missing credential stops the run.

| Agent | Subscription | API |
| --- | --- | --- |
| Codex (`codex`) | ChatGPT file login in `RJB_CODEX_AUTH` (defaults to `~/.codex/auth.json`) and matching executable `RJB_CODEX_HOST` | `CODEX_API_KEY` or, if unset or empty, `OPENAI_API_KEY` |
| Claude Code (`claude`) | `CLAUDE_CODE_OAUTH_TOKEN` from `claude setup-token` | `ANTHROPIC_API_KEY` |
| Antigravity (`agy`) | Set `RJB_AGY_TOKEN` to the CLI OAuth token file. Include the effort suffix in the model ID. | Unsupported |

For [Codex](https://developers.openai.com/codex/noninteractive/), use a file-backed ChatGPT login for subscription runs. Set RJB_CODEX_HOST to the matching codex-code-mode-host binary or place it beside the main executable under its Linux release name. For API runs the helper is optional. Set it for both modes when comparing runs with the same tools.

For [Claude Code](https://code.claude.com/docs/en/authentication), run `claude setup-token` outside Docker and supply the resulting subscription token through a secret manager or private environment variable. The runner does not import your interactive Claude session. Keep secrets out of command arguments and files in the checkout.

Example for a personal Codex login, assuming the executables and login already exist:

```sh
export AGENT_BIN="$HOME/bin/codex"
export RJB_CODEX_HOST="$HOME/bin/codex-code-mode-host"
export RJB_CODEX_AUTH="$HOME/.codex/auth.json"
export MODEL=gpt-6.3-astra
AGENT=codex RJB_AUTH=subscription bash runner/run_trial.sh smoke
./rjbench run --agent codex --auth subscription --model "$MODEL" --time-limit 5m --out trials/first
```

Even the provider smoke test can incur charges. The CLI flags depend on the installed version. Save the version and executable hashes with any comparisons.

## Trust boundary

The agent runs arbitrary commands with CLI permission prompts disabled inside Docker. It can access credentials supplied to it and has outbound connectivity. The no-web and no-delegation rules also rely on instructions and transcript review. Use an isolated host, a dedicated account or short-lived role with minimal permissions, and external spending controls. Never mount a personal home directory, Docker socket or unrelated secrets. Use only trusted binaries and model identifiers.

Keep the entire trial directory private, including agent-state, work, transcripts, prompt expansions and logs. Redaction is best effort. Review even aggregate outputs before sharing them. Inspect agent tool calls for rule violations. For Antigravity use runner/audit_agy.py and review flags manually.

For a provider outage, review the transcript before using the low-level revive command. Restore the original AGENT, RJB_AUTH, MODEL, EFFORT, IMAGE, CPUSET, executable and authentication settings, then run `bash runner/run_trial.sh revive trials/first`. Record the interruption and verify again.

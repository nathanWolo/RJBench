# Reproducing an experiment

Use suites/completion.json, 7200 seconds, three pinned logical CPUs (CPUSET defaults to 0-2 in the wrapper), a fresh working directory, no seed work and no plateau stopping. Each jump starts independently with a full clip. Some numbered jumps are grouped. A point requires an official finish, with no bonus for speed. The toolkit checks time when submission starts. A valid submission can finish replaying after the deadline.

For speedruns specify the map and the search budget separately. Beef uses a 14-hour example and Serenity a 12-hour example. A finished run is ranked by total server ticks at 0.015 seconds each. Partial course progress is useful for search but does not count as a finish.

The original prompt templates are runner/prompt_completion.md and runner/prompt.md. The runner fills in the task, resource limits and resume policy and saves the rendered prompt. Each task pins its BSP by SHA-256. Record the source commit, image ID, TF2 build ID, map hashes, CLI version and hash, model, effort, authentication route, CPU, pinning, simultaneous workloads, interruptions, and any changed settings. SteamCMD pulls the available server build. Preserve a local server archive or the exact image if you need to repeat the physics later.

Replay on the original CPU model and OS when possible. CPU and game builds can change trajectories. The same model can also choose different strategies on repeated trials.

## Reading results

The runner saves an agent description, task or expanded suite, prompt, toolkit ledgers and transcript. The final manifest summarizes the clock and harness checks, replay status, CPU and submission counts. Look for clock_ok and verified, then check points_verified or finished and ticks. Verification can succeed with zero points or an unfinished speedrun. A partial trial is not a full-budget observation. Check the exit and session history before comparing results.

Standalone verify uses the image ID in the trial and reruns the best saved inputs. It does not recertify the clock or audit tool use. Only inspect trusted local trial folders. For independent competition scoring, regenerate tasks from trusted definitions and review the integrity of the environment. Local checks alone cannot authenticate a third party's score.

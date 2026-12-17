# RJBench v1.0

Can an agent write the inputs for a Team Fortress 2 rocket jump? RJBench runs those inputs on a TF2 dedicated server, scores them, and replays official submissions on fresh servers to check that they work.

**Completion** gives an agent two hours to solve 158 independent jumps across six maps (though you are of course welcome to extend this by adding more maps), in any order. Each solved jump earns one point. **Speedrun** starts the bot at the beginning of one map and minimizes finish time.
## Quick start

(Note: The main way I interacted with this project was via agents, e.g "Codex, run experiments XYZ". I recommend you do the same, and let them read this documentation. So with that in mind, it was not really developed to be ergonomic for humans to interact with directly. My apologies.)

Use Linux x86-64 or Ubuntu in WSL2, Bash, Python 3.10+, curl and Docker with BuildKit and named build contexts. Keep the checkout and trial outputs on the Linux filesystem for normal permissions. Allow at least 60 GB of free space for the server and more for the build cache and trial outputs.

```sh
./setup.sh
./rjbench example
```

Setup uses SteamCMD to install the TF2 dedicated server, builds the plugins, downloads and checks the maps, warms up TF2 and runs a deterministic replay test. It builds local images named `rjbench-public:base` and `rjbench-public:v1.0`. The example compares three shot angles in real TF2. Neither command needs model credentials.

To save a private server archive, install zstd and run `bash docker/make-server-archive.sh /absolute/path/to/archive`. To reuse game files, set `TF2_ARCHIVE_DIR` to a directory containing only `tf2-server.tar.zst` (server/ and steamclient.so at archive root) and/or `MAPS_DIR` to a directory of uncompressed BSPs. Missing additional maps are downloaded. The base build always downloads Beef. If a checksum fails, obtain the matching map revision instead of changing the expected hash.

## Run an experiment

[Configure an agent](docs/agents.md) first. The following commands consume your own provider quota. Use new output directories. Paths are relative to the checkout root.

```sh
./rjbench run --agent codex --auth subscription --model "$MODEL" --effort max --out trials/completion
./rjbench run --agent claude --auth api --model "$CLAUDE_MODEL" --map jump_beef --time-limit 14h --out trials/beef
```

Run `./rjbench run --help` for the other options. The runner automatically checks the clock and replays submissions at the end. Inspect `manifest.json` and `verify.txt` in each trial. To replay again or export a geometry-based video from official inputs:

```sh
./rjbench verify trials/completion
./rjbench render trials/completion --jump jump_beef__j01_02 --out results/jump.mp4
./rjbench render trials/beef --out results/beef.mp4
```

A video requires a saved submission. Choose a task stem from the trial's suite directory. The renderer uses map geometry. The optional camera plugin source is for separate native client workflows.

## Guides

- [Benchmark rules, reproducibility and verification](docs/benchmark.md)
- [Agent setup and isolation](docs/agents.md)
- [Python tools and custom tasks](docs/toolkit.md)
- [Hardware and provider diagnostics](docs/diagnostic.md)

## Tests

```sh
python3 -m unittest discover -s tests
python3 runner/test_diagnostic.py
./rjbench selftest
bash tests/auth.sh
bash tests/smoke.sh
```

The smoke test uses a mock CLI, makes a synthetic submission in each track, and renders a short video. It leaves its temporary directory for inspection. No model account is needed.

## Distribution

This source tree contains task specifications and tools. TF2, community maps, MetaMod:Source, SourceMod, TF2-DesyncFix and provider CLIs are separate third-party dependencies. Do not publish built images, game archives, logins or trial folders.

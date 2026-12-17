# Diagnostics

On an idle host run `./rjbench diagnose > results-host.json`. Set CPUSET to exactly three logical CPUs. The offline workload uses synthetic movement, shots, geometry traces and numerical search. It reports median timings and state fingerprints. Compare reports from the same diagnostic version.

For provider timings, configure Codex as in agents.md and run `AGENT=codex CPUSET=0-2 bash runner/run_trial.sh calibrate > results-provider.json`. This consumes provider quota. Inspect the output for machine-specific information before sharing.

Compare two like-for-like JSON reports with `python3 runner/diagnostic.py compare first.json second.json`. Simulation throughput and model response time measure different workloads. Neither is a direct correction factor for benchmark scores.

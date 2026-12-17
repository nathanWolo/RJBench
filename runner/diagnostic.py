"""RJBench calibration. See docs/diagnostic.md. Includes system information and hashes."""
import argparse
import hashlib
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VERSION = "1.0"
median = statistics.median


def identity(kind):
    cpus = sorted(os.sched_getaffinity(0))
    if len(cpus) != 3:
        raise SystemExit("Pin exactly three logical CPUs")
    cpu = next(line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
               if line.startswith("model name"))
    cores = [Path(f"/sys/devices/system/cpu/cpu{i}/topology/thread_siblings_list") for i in cpus]
    return dict(version=VERSION, kind=kind, cpu=cpu, cpus=cpus, kernel=platform.release(),
                sibling_sets=[p.read_text().strip() if p.exists() else None for p in cores])


def hardware():
    import numpy as np
    sys.path.insert(0, "/opt/rjbench/harness")
    import rjb
    import mapgeo
    report = identity("hardware")
    task = rjb.load_task("tasks/jump_beef_full.json")
    # Synthetic movement and shots. No model outputs or successful route needed.
    ticks = [rjb.make_tick(8 | (7 if i % 100 == 0 else 0), 450, 0,
                           80 if i % 100 == 0 else 0, (i * 2) % 360 - 180)
             for i in range(546)]
    report.update(image_id=os.environ["DIAG_IMAGE"],
                  input_sha256=hashlib.sha256(repr(ticks).encode()).hexdigest())

    def job(lane, batch):
        name = f"diag{lane}"
        start = time.perf_counter()
        runs = rjb.evaluate(task, batch, out=name, log=True)
        elapsed = time.perf_counter() - start
        if not all(x["round_ok"] and x["ticks_played"] == len(b) for x, b in zip(runs, batch)):
            raise RuntimeError("Invalid simulation")
        return elapsed

    def measure(lanes, batch):
        start = time.perf_counter()
        with ThreadPoolExecutor(lanes) as pool:
            durations = list(pool.map(lambda i: job(i, batch), range(lanes)))
        elapsed = time.perf_counter() - start
        return dict(wall_s=elapsed, lane_s=durations, runs=lanes * len(batch),
                    input_ticks=lanes * sum(map(len, batch)))

    # Unmeasured warm-up also captures a state fingerprint.
    job(0, [ticks])
    log = rjb.RESULTS / "diag0/diag0_t0000.log"
    states = rjb.read_states(log)
    report.update(state_sha256=hashlib.sha256(repr(rjb.load_log(log)).encode()).hexdigest())
    geo = mapgeo.MapGeometry(str(rjb.TF / "maps/jump_beef.bsp"), listed_only=True)
    points = [s["pos"] for s in states]
    batch = [ticks[:n] for n in (128, 256, 384, 546)] * 16
    rounds = []
    for i in range(3):
        print(f"Hardware round {i + 1}/3", file=sys.stderr, flush=True)
        row = {"short": measure(1, [ticks[:1]])}
        for lanes in ([1, 3] if i % 2 == 0 else [3, 1]):
            row[f"batch{lanes}"] = measure(lanes, batch)
        start = time.perf_counter()
        fractions = [geo.trace(p, q)["fraction"] for _ in range(6) for p, q in zip(points, points[8:])]
        row.update(trace_s=time.perf_counter() - start, traces=len(fractions), trace_sum=sum(fractions))
        # Fixed least-squares search over measured positions, independent of agent code.
        rng = np.random.default_rng(123)
        x = np.asarray(points[::5])
        target = x[:, 2]
        design = np.column_stack((x[:, :2], np.ones(len(x))))
        start = time.perf_counter()
        best = float("inf")
        for _ in range(96):
            residual = design @ rng.normal(size=(3, 4096)) - target[:, None]
            best = min(best, float(np.min(np.sum(residual ** 2, axis=0))))
        row.update(search_s=time.perf_counter() - start, search_loss=best)
        rounds.append(row)
    report["rounds"] = rounds
    report["median_s"] = {key: median(r[key]["wall_s"] for r in rounds)
                          for key in ("short", "batch1", "batch3")}
    report["median_s"].update({k: median(r[k] for r in rounds) for k in ("trace_s", "search_s")})
    report["runs_per_s"] = {k: rounds[0][k]["runs"] / report["median_s"][k]
                            for k in ("batch1", "batch3")}
    return report


def prompt(size, sample):
    # Same output at both context lengths. Different prefixes limit cross-sample cache hits.
    rows = [f"{i:03d} {hashlib.sha256(f'{sample}-{size}-{i}'.encode()).hexdigest()[:8]}"
            for i in range(size)]
    expected = "\n".join(f"row {i:03d} | status ready | sample {sample}" for i in range(64))
    return ("Do not use tools. Copy the final 64 rows after BEGIN exactly, one per line. "
            "No markdown or commentary. Ignore the preceding data.\n" +
            "\n".join(rows) + "\nBEGIN\n" + expected), expected


def parse_response(stdout, expected, seconds):
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    if not events or events[-1]["type"] != "turn.completed":
        raise ValueError("Incomplete Codex turn")
    items = [e["item"] for e in events if e["type"] == "item.completed"]
    if any(e["type"] in ("error", "turn.failed") for e in events):
        raise ValueError("Codex reported a retry or error")
    if any(x["type"] not in ("agent_message", "reasoning") for x in items):
        raise ValueError("Unexpected tool use")
    output = "\n".join(x["text"] for x in items if x["type"] == "agent_message")
    usage = events[-1]["usage"]
    if output.strip() != expected or usage["output_tokens"] <= 0:
        raise ValueError("Output failed the exact-copy check")
    return dict(seconds=seconds, output_tps=usage["output_tokens"] / seconds,
                **{k: usage.get(k) for k in ("input_tokens", "cached_input_tokens",
                                             "output_tokens", "reasoning_output_tokens")})


def provider():
    report = identity("provider")
    pub = Path("/run/rjb")
    report["agent"] = json.loads((pub / "agent.json").read_text())
    report["cases"] = {"short": [], "long": []}
    path = Path("input.txt").resolve()
    for sample in range(3):
        for size in ([0, 1024] if sample % 2 == 0 else [1024, 0]):
            case = "long" if size else "short"
            print(f"Codex {case} {sample + 1}/3", file=sys.stderr, flush=True)
            body, expected = prompt(size, sample)
            path.write_text(body)
            start = time.perf_counter()
            result = subprocess.run(["timeout", "240", "bash", str(pub / "start.sh"), str(path)],
                                    capture_output=True, text=True)
            elapsed = time.perf_counter() - start
            if result.returncode:
                raise SystemExit(f"Codex failed (exit {result.returncode}). Check model, quota and login.")
            report["cases"][case].append(parse_response(result.stdout, expected, elapsed))
    for key in ("seconds", "output_tps"):
        report["median_" + key] = {k: median(r[key] for r in rows)
                                   for k, rows in report["cases"].items()}
    return report


def compare(ref, target, share):
    kind = ref["kind"]
    if ref["version"] != VERSION or target["version"] != VERSION or kind != target["kind"]:
        raise ValueError("Mismatched diagnostic versions or types")
    if kind == "hardware":
        if share is not None:
            raise ValueError("Use --share only for provider diagnostics")
        if ref["input_sha256"] != target["input_sha256"]:
            raise ValueError("Different inputs")
        return dict(target_time_over_reference={k: target["median_s"][k] / v
                                               for k, v in ref["median_s"].items()},
                    same_image=ref["image_id"] == target["image_id"],
                    identical_states=ref["state_sha256"] == target["state_sha256"])
    if kind != "provider":
        raise ValueError("Expected provider or hardware diagnostics")
    if ref["agent"]["model"] != target["agent"]["model"] or ref["agent"]["effort"] != target["agent"]["effort"]:
        raise ValueError("Compare the same model and effort")
    ratios = {k: target["median_seconds"][k] / v for k, v in ref["median_seconds"].items()}
    result = dict(target_time_over_reference=ratios,
                  same_cli=ref["agent"]["sha256"] == target["agent"]["sha256"],
                  same_image=ref["agent"]["image_id"] == target["agent"]["image_id"])
    if share is not None:
        if not 0 <= share <= 1:
            raise ValueError("Model-bound share must be in [0,1]")
        if not result["same_cli"] or not result["same_image"]:
            raise ValueError("Match CLI and image before estimating time limits")
        result["reference_model_bound_share"] = share
        result["illustrative_minutes_only"] = {k: round(120 * (1 + share * (v - 1)), 2)
                                               for k, v in ratios.items()}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("hardware")
    sub.add_parser("provider")
    pair = sub.add_parser("compare")
    pair.add_argument("reference", type=Path)
    pair.add_argument("target", type=Path)
    pair.add_argument("--share", type=float, help="Assumed reference fraction blocked on model responses")
    args = parser.parse_args()
    if args.mode == "compare":
        result = compare(json.loads(args.reference.read_text()), json.loads(args.target.read_text()), args.share)
    else:
        result = hardware() if args.mode == "hardware" else provider()
    print(json.dumps(result, indent=2, allow_nan=False))

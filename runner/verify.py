"""Replay local official submissions using the immutable trial image."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


def summarize(result, ledger=None):
    if ledger is None:
        claimed = result["points_claimed"]
        verified = result["points_verified"]
        return dict(points_verified=verified, points_total=result["points_total"],
                    verified=verified == claimed, points_claimed=claimed)
    score = result["score"]
    units = score["progress"]["course_units"]
    ticks = ledger.get("best_official_ticks")
    match = (ticks == score["ticks"] if score["finished"] else
             ticks is None and abs(units - (ledger.get("best_official_progress") or 0)) < 0.05)
    return dict(verified=result["deterministic"] and match, finished=score["finished"],
                ticks=score["ticks"] if score["finished"] else None, course_units=units)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    parser.add_argument("--record", action="store_true", help="update runner summary")
    args = parser.parse_args()
    root = args.trial.resolve()
    image = json.loads((root / "agent.json").read_text())["image_id"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
        parser.error("Expected an immutable Docker image ID")
    report = root / "verify.txt"
    if args.record:
        report.unlink(missing_ok=True)
    cmd = ["docker", "run", "--rm", "--network", "none", "--pull=never"]
    suite = root / "suite"
    toolkit = root / "results/toolkit"
    ledger = None
    if suite.is_dir():
        cmd += ["-v", f"{suite}:/suite:ro", "-v", f"{toolkit}:/tk:ro", image,
                "python", "harness/suite.py", "--suite", "/suite/suite.json", "verify", "/tk"]
    else:
        task = root / "task.json"
        spec = json.loads(task.read_text())
        folder = toolkit / (spec["name"] + "__" + spec["run"])
        best = folder / "best_official.txt"
        if not best.is_file():
            sys.exit("No official submission to verify")
        ledger = json.loads((folder / "ledger.json").read_text())
        cmd += ["-v", f"{task}:/task.json:ro", "-v", f"{best}:/inputs.txt:ro",
                image, "selftest", "/inputs.txt", "/task.json"]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, text=True)
    if args.record:
        report.write_text(proc.stdout)
    if proc.returncode:
        sys.exit("Replay failed. Check the image and game logs.")
    result = json.loads(proc.stdout[proc.stdout.index("{"):])
    summary = summarize(result, ledger)
    if args.record:
        path = root / "manifest.json"
        manifest = json.loads(path.read_text())
        if ledger is None and summary["points_claimed"] != manifest["points_claimed"]:
            sys.exit("Replay and trial disagree on the number of claims")
        manifest.update(summary)
        path.write_text(json.dumps(manifest, indent=2) + "\n")
        if not manifest["clock_ok"]:
            sys.exit("Clock or harness check failed")
    print("verified:", json.dumps(summary))
    if not summary["verified"]:
        sys.exit("Replay disagrees with official submissions")


if __name__ == "__main__":
    main()

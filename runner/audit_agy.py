"""Review an Antigravity transcript for unexpected tools and suspicious input.

This audits logged actions. It does not prove that arbitrary shell code stayed offline.
"""
import argparse
import collections
import json
from pathlib import Path
import re

LOCAL = set("""
read_file write_file edit_file run_command command_status send_command_input
find_by_name grep_search list_dir multi_replace_file_content replace_file_content
sed_file view_file write_to_file wait wait_5_seconds finish update_steps manage_task
""".split())
REVIEW = re.compile(
    r"https?://|\b(?:curl|wget|ssh|scp|nc|telnet|requests|urllib|httpx|aiohttp|socket|"
    r"subagent|codex|claude|[\w-]+-cli\s+chat|gemini|agy|pip3?\s+install|npm\s+install)\b", re.I
)


def audit(path):
    calls = {}
    flags = set()
    models = set()
    for number, line in enumerate(path.open(encoding="utf-8", errors="replace"), 1):
        try:
            event = json.loads(line)
        except ValueError:
            if line.strip().startswith("{"):
                flags.add(f"line {number}: malformed event")
            continue
        if event.get("event") == "init":
            models.add(event["init"]["model"])
        step = event.get("step_update", {})
        if step.get("step_type") != "tool":
            continue
        info = step.get("tool_info", {})
        name = step.get("tool_name") or info.get("name") or "unknown"
        key = (step.get("conversation_id"), step.get("step_index"), name)
        calls.setdefault(key, number)
        prefix = f"line {calls[key]}: {name}"
        if name not in LOCAL:
            flags.add(prefix + " outside local tool list")
        if "denied by pre-tool hook" in str(info.get("error", "")) + str(info.get("output", "")):
            flags.discard(prefix + " outside local tool list")
            flags.add(prefix + " denied by hook")
        params = str(info.get("parameters", {}))
        # Antigravity stores long local command outputs under this directory.
        params = params.replace("/home/rjb/.gemini/antigravity-cli/brain/", "")
        for match in REVIEW.finditer(params):
            flags.add(prefix + " review " + match.group().lower())
    print("Models:", ", ".join(sorted(models)))
    print("Tool calls:", dict(collections.Counter(key[2] for key in calls)))
    if not models or not calls:
        flags.add("Missing model or tool events")
    for flag in sorted(flags):
        print(flag)
    print(f"{len(flags)} items for review")
    return bool(flags)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("transcript", type=Path)
    raise SystemExit(audit(parser.parse_args().transcript))

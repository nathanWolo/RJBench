"""Summarize Codex trials without exporting model text or command arguments."""
import argparse
import json
from datetime import datetime
from pathlib import Path


def records(path):
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.startswith("{"):
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                if line.endswith("\n"):
                    raise  # allow an incomplete last line while monitoring


def union_seconds(spans):
    total = end = 0
    for start, stop in sorted(spans):
        total += max(0, stop - max(start, end))
        end = max(end, stop)
    return total


def analyze(path):
    meta = json.loads((path / "agent.json").read_text())
    if meta["agent"] != "codex":
        raise ValueError("Expected a Codex trial")
    start, stop, tokens, ended = None, None, 0, False
    for row in records(path / "transcript.jsonl"):
        kind = row.get("type")
        if kind == "rjb_clock_started":
            start = row["time"]
            stop = start + row["time_limit_s"]
        if kind == "rjb_revive":
            raise ValueError("Revived trials require separate clock windows")
        if kind == "turn.completed":
            tokens += row["usage"]["output_tokens"]
        if kind == "rjb_exit":
            ended = True
    if start is None:
        raise ValueError("Missing trial clock")
    spans, calls, usage = [], {}, []
    compactions = unmatched = 0
    last = start
    for file in sorted((path / "agent-state/codex-sessions").rglob("*.jsonl")):
        previous = 0
        for row in records(file):
            t = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00")).timestamp()
            if t < start:
                continue
            last = max(last, min(stop, t))
            item = row["payload"]
            kind = item.get("type")
            if row["type"] == "response_item" and item.get("call_id"):
                key = item["call_id"]
                if kind in ("custom_tool_call", "function_call") and t <= stop:
                    calls[key] = t
                elif kind in ("custom_tool_call_output", "function_call_output"):
                    if key in calls:
                        spans.append((calls.pop(key), min(t, stop)))
                    elif t <= stop:
                        unmatched += 1
            if t > stop:
                continue
            if row["type"] == "compacted":
                compactions += 1
            # CLI cumulative totals match turn.completed for a single session.
            # Raw token_usage_record sums may also count compaction requests.
            if row["type"] == "event_msg" and kind == "token_count" and item.get("info"):
                count = item["info"]["total_token_usage"]["output_tokens"]
                if count < previous:
                    raise ValueError("Codex counter decreased within one session")
                if count > previous:
                    usage.append((t, count - previous))
                previous = count
    elapsed = last - start
    total = sum(n for _, n in usage)
    result = dict(model=meta["model"], cli=meta["version"], effort=meta["effort"],
                  login=meta.get("login", "unspecified"), runner_exited=ended,
                  completed_turn_output_tokens=tokens or None, window_output_tokens=total or None,
                  usage_records=len(usage), compactions=compactions,
                  observed_s=round(elapsed, 2), paired_calls=len(spans),
                  unmatched_calls=unmatched + len(calls),
                  tool_span_s=round(union_seconds(spans), 2) if spans else None)
    if not total or not elapsed:
        result["warning"] = "Missing timestamped usage. No token curve or rate available."
        return result
    result["wall_output_tps"] = round(total / elapsed, 2)
    finishes = []
    files = list((path / "results/toolkit").glob("*/runs.jsonl"))
    for f in files:
        times = [r["time"] for r in records(f) if r["kind"] == "submit" and r.get("valid", True)
                 and r["finished"] and start <= r["time"] <= last]
        if times:
            finishes.append(min(times))
    # Stay just below the budget. A response is only timestamped at completion.
    curve = []
    cumulative = 0
    for t, n in sorted(usage):
        while cumulative + n > (len(curve) + 1) * 25000:
            curve.append(dict(budget=(len(curve) + 1) * 25000, seconds=round(t - start, 2),
                              provisional_points=sum(s < t for s in finishes) if files else None))
        cumulative += n
    result["before_crossing"] = curve
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("trial", type=Path)
    print(json.dumps(analyze(parser.parse_args().trial), indent=2))

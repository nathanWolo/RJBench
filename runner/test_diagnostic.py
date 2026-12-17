import json
import tempfile
import unittest
from pathlib import Path

from diagnostic import VERSION, compare, parse_response, prompt
from trial_diagnostic import analyze, union_seconds


class DiagnosticTests(unittest.TestCase):
    def test_fixed_outputs(self):
        small, expected = prompt(0, 0)
        large, expected2 = prompt(1024, 0)
        self.assertEqual(expected, expected2)
        self.assertEqual(len(expected.splitlines()), 64)
        self.assertGreater(len(large), len(small))
        events = [dict(type="item.completed", item=dict(type="agent_message", text=expected)),
                  dict(type="turn.completed", usage=dict(output_tokens=600))]
        raw = "\n".join(map(json.dumps, events))
        self.assertEqual(parse_response(raw, expected, 10)["output_tps"], 60)
        with self.assertRaises(ValueError):
            parse_response(raw, "wrong", 10)
        with self.assertRaises(ValueError):
            parse_response('{"type":"error"}\n' + raw, expected, 10)

    def test_time_sensitivity(self):
        def sample(seconds, model):
            return dict(kind="provider", version=VERSION, median_seconds={"short": seconds},
                        agent=dict(model=model, effort="max", sha256="a", image_id="b"))
        ref = sample(10, "gpt-6.2-astra")
        target = sample(20, "gpt-6.2-astra")
        self.assertNotIn("illustrative_minutes_only", compare(ref, target, None))
        self.assertEqual(compare(ref, target, .25)["illustrative_minutes_only"]["short"], 150)
        with self.assertRaises(ValueError):
            compare(ref, target, 2)
        with self.assertRaises(ValueError):
            compare(ref, sample(20, "gpt-6.3-astra"), .5)

    def test_parallel_tools_and_budget(self):
        self.assertEqual(union_seconds([(3, 6), (1, 4), (2, 3), (8, 9)]), 6)
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "agent.json").write_text(json.dumps(dict(
                agent="codex", model="test", version="1", effort="max")))
            (root / "transcript.jsonl").write_text(json.dumps(dict(
                type="rjb_clock_started", time=0, time_limit_s=10)))
            sessions = root / "agent-state/codex-sessions"
            sessions.mkdir(parents=True)
            with (sessions / "log.jsonl").open("w") as f:
                for s, n in [(1, 15000), (2, 15000), (5, 30000), (11, 60000)]:
                    print(json.dumps(dict(timestamp=f"1970-01-01T00:00:{s:02d}Z", type="event_msg",
                                         payload=dict(type="token_count", info=dict(
                                             total_token_usage=dict(output_tokens=n))))), file=f)
            task = root / "results/toolkit/task"
            task.mkdir(parents=True)
            (task / "runs.jsonl").write_text('\n'.join(json.dumps(dict(
                kind="submit", time=s, finished=True)) for s in [2, 3]))
            result = analyze(root)
            self.assertEqual(result["window_output_tokens"], 30000)
            self.assertEqual(result["before_crossing"][0]["provisional_points"], 1)


if __name__ == "__main__":
    unittest.main()

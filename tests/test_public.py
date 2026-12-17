import json
from pathlib import Path
import unittest
from runner.verify import summarize


class PublicTests(unittest.TestCase):
    def test_suite(self):
        root = Path(__file__).resolve().parents[1]
        suite = json.loads((root / "suites/completion.json").read_text())
        self.assertEqual(suite["scoring"], "completion")
        maps, tasks = set(), set()
        for path in suite["jump_files"]:
            spec = json.loads((root / path).read_text())
            self.assertNotIn("reference", spec)
            base = json.loads((root / spec["base"]).read_text())
            self.assertEqual(base["map"], spec["map"])
            self.assertRegex(base["map_sha256"].lower(), "^[0-9a-f]{64}$")
            maps.add(spec["map"])
            for jump in spec["jumps"]:
                tasks.add((spec["map"], jump["name"]))
        self.assertEqual((len(maps), len(tasks)), (6, 158))

    def test_replay(self):
        report = dict(points_claimed=2, points_verified=1, points_total=158)
        self.assertFalse(summarize(report)["verified"])
        report["points_verified"] = 2
        self.assertTrue(summarize(report)["verified"])
        result = dict(deterministic=True, score=dict(finished=True, ticks=100,
                                                      progress=dict(course_units=500)))
        ledger = dict(best_official_ticks=100)
        self.assertTrue(summarize(result, ledger)["verified"])
        result["deterministic"] = False
        self.assertFalse(summarize(result, ledger)["verified"])

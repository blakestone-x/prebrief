"""Exercise navigation scoring through its offline CLI with fictional traces."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGET = "private/src.py"
MISS = "other.py"
ROW = dict(
    id="private-task", targets=["alternate.py", TARGET], budget=64,
    baseline=dict(brief=f"{TARGET} ``{TARGET}`` `{TARGET}.bak`", opens=[MISS] * 3 + [TARGET], accepted=None),
    hinted=dict(brief="private note", opens=[MISS, MISS, TARGET], accepted=True),
)


class NavigationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "private.json"

    def cli(self, *args, status=0):
        result = subprocess.run(
            [sys.executable, "-B", "-S", "bench/navigation.py", *args],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        self.assertNotIn("private", (result.stdout + result.stderr).lower())
        if status:
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        else:
            self.assertEqual(result.stderr, "")
            return json.loads(result.stdout)

    def test_demo_preserves_losses_and_unknown_outcomes(self):
        self.assertEqual(self.cli("--demo"), {
            "schema": "prebrief-navigation/v1", "demo": True, "tasks": 3,
            "metrics": {
                "surfaced": dict(baseline=0, hinted=2, gained=2, lost=0, paired=3, unknown=0),
                "opened": dict(baseline=1, hinted=2, gained=2, lost=1, paired=3, unknown=0),
                "accepted": dict(baseline=1, hinted=0, gained=0, lost=1, paired=2, unknown=1),
            },
            "opened_gain_acceptance": dict(passed=0, failed=1, unknown=1),
        })

    def test_repeated_opens_count_and_acceptance_is_independent(self):
        second = dict(ROW, id="private-second", budget=16,
                      baseline=dict(brief="雪 `alternate.py`", opens=[], accepted=False),
                      hinted=dict(brief="no path", opens=[], accepted=True))
        data = json.dumps([ROW, second]).encode().ljust(1 << 20)
        self.path.write_bytes(data)
        self.assertEqual(self.cli(self.path), {
            "schema": "prebrief-navigation/v1", "demo": False, "tasks": 2,
            "metrics": {
                "surfaced": dict(baseline=1, hinted=0, gained=0, lost=1, paired=2, unknown=0),
                "opened": dict(baseline=0, hinted=1, gained=1, lost=0, paired=2, unknown=0),
                "accepted": dict(baseline=0, hinted=1, gained=1, lost=0, paired=1, unknown=1),
            },
            "opened_gain_acceptance": dict(passed=1, failed=0, unknown=0),
        })
        self.path.write_bytes(data + b" ")
        self.cli(self.path, status=2)

    def test_rejects_invalid_traces_without_echo_or_partial_report(self):
        self.cli(self.path, status=2)
        self.cli("--demo", self.path, status=2)
        for changes in (dict(id=ROW["id"]), dict(extra=True), dict(targets=[]),
                        dict(targets=[TARGET, TARGET]), dict(targets=["../private"]),
                        dict(budget=1), dict(budget=True),
                        dict(hinted=dict(ROW["hinted"], accepted=1)),
                        dict(hinted=dict(ROW["hinted"], brief=" ")),
                        dict(hinted=dict(ROW["hinted"], opens=[MISS] * 3 + ["/private"]))):
            with self.subTest(changes=changes):
                self.path.write_text(json.dumps([ROW, {**ROW, "id": "second", **changes}]), encoding="utf-8")
                self.cli(self.path, status=2)
        duplicate = json.dumps([ROW]).replace('"budget":', '"budget": 64, "budget":')
        self.path.write_text(duplicate, encoding="utf-8")
        self.cli(self.path, status=2)

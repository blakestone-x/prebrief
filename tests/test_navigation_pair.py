"""Join independently recorded navigation traces through the offline CLI."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REVIEW, BASE, HINT = (ROOT / "bench/navigation" / f"{name}.json" for name in ("review", "baseline", "hinted"))


class NavigationPairTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "private.json"

    def cli(self, *files, status=0):
        result = subprocess.run(
            [sys.executable, "-B", "-S", "bench/navigation.py", "--pair", *files],
            cwd=ROOT, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, status, result.stderr)
        for marker in ("private", "fare", "zone", "toy-tram", "src/", "traceback"):
            self.assertNotIn(marker, (result.stdout + result.stderr).lower())
        if status:
            self.assertTrue(result.stderr)
            self.assertEqual(result.stdout, "")
        else:
            self.assertEqual(result.stderr, "")
            return json.loads(result.stdout)

    def test_shuffled_traces_count_gain_and_loss_even_when_total_unchanged(self):
        report = self.cli(REVIEW, BASE, HINT)
        self.assertEqual(report, {
            "schema": "prebrief-navigation/v1", "demo": False, "tasks": 2,
            "metrics": {
                "surfaced": dict(baseline=0, hinted=1, gained=1, lost=0, paired=2, unknown=0),
                "opened": dict(baseline=1, hinted=1, gained=1, lost=1, paired=2, unknown=0),
                "accepted": dict(baseline=0, hinted=1, gained=1, lost=0, paired=1, unknown=1),
            },
            "opened_gain_acceptance": dict(passed=1, failed=0, unknown=0),
        })
        self.path.write_text(json.dumps(json.loads(REVIEW.read_bytes())[::-1]), encoding="utf-8")
        self.assertEqual(self.cli(self.path, BASE, HINT), report)

    def test_requires_exact_task_sets_and_separate_roles(self):
        self.cli(REVIEW, BASE, status=2)
        self.cli(REVIEW, HINT, BASE, status=2)
        review = json.loads(REVIEW.read_bytes())
        for rows in (review[:1], review + review[:1], [dict(review[0], accepted=True), review[1]]):
            self.path.write_text(json.dumps(rows), encoding="utf-8")
            self.cli(self.path, BASE, HINT, status=2)

    def test_rejects_drift_run_reuse_and_invalid_trace_without_output(self):
        first, other = json.loads(HINT.read_bytes())
        baseline = json.loads(BASE.read_bytes())
        for changes in (
            dict(id="private"), dict(task="private"), dict(checkout="private"), dict(check="private"),
            dict(budget=65), dict(targets=["private"]), dict(run_id=" private"), dict(run_id="a\nb"),
            dict(run_id=other["run_id"]), dict(run_id=baseline[0]["run_id"]),
            dict(accepted=1), dict(brief="private" * 10),
        ):
            with self.subTest(changes=changes):
                rows = [dict(first, **changes), other]
                self.path.write_text(json.dumps(rows), encoding="utf-8")
                self.cli(REVIEW, BASE, self.path, status=2)

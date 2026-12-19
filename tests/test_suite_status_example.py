"""The portfolio status example consumes only two aggregate reports."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from prebrief.store import Store
from prebrief.client import register
from prebrief import make_decision, project_events


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "suite_status.py"
LANES = dict(schemaVersion=1, source="lane-manager", kind="saved-lane-summary",
             total=3, fresh=2, resume=1, skipped=1)
STATS = {"last_24h": {}, "current": {"live_agents": 1}}


class SuiteStatusExample(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lanes = self.root / "lanes.json"
        self.stats = self.root / "prebrief.json"
        self.lanes.write_text(json.dumps(LANES), encoding="utf-8")
        self.stats.write_text(json.dumps(STATS), encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", *map(str, args)],
                              cwd=ROOT, capture_output=True, encoding="utf-8",
                              timeout=10, check=False)

    def run_example(self):
        return self.run_cli(EXAMPLE, self.lanes, self.stats)

    def test_combines_saved_and_live_counts_without_changing_either_source(self):
        source = self.root / "synthetic-source.db"
        snapshot = self.root / "synthetic-snapshot.db"
        store = Store(str(source))
        try:
            register(store, "synthetic-live-id", "synthetic-session", "builder", "synthetic task")
        finally:
            store.close()
        backup = self.run_cli("-m", "prebrief", "backup", snapshot, "--db", source)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        before = snapshot.read_bytes()
        stats = self.run_cli("-m", "prebrief", "stats", "--db", snapshot)
        self.assertEqual(stats.returncode, 0, stats.stderr)
        self.stats.write_text(stats.stdout, encoding="utf-8")
        inputs = [self.lanes.read_bytes(), self.stats.read_bytes()]

        result = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("saved restore plan: 3 total (2 start fresh, 1 attempt resume); skipped files: 1", result.stdout)
        self.assertIn("live agents when stats ran: 1", result.stdout)
        self.assertIn("Do not add or match these counts.", result.stdout)
        self.assertNotIn("synthetic-", result.stdout)
        self.assertEqual([self.lanes.read_bytes(), self.stats.read_bytes()], inputs)
        self.assertEqual(snapshot.read_bytes(), before)
        self.assertFalse(list(self.root.glob("synthetic-snapshot.db-*")))

    def test_reports_pending_decision_in_an_actual_backup(self):
        source = self.root / "synthetic-source.db"
        snapshot = self.root / "synthetic-snapshot.db"
        store = Store(str(source))
        try:
            first = make_decision(store, "synthetic-project", "session", "private-title-one", "older")
            project_events(store, upto=first)
            make_decision(store, "synthetic-project", "session", "private-title-two", "newer")
        finally:
            store.close()

        backup = self.run_cli("-m", "prebrief", "backup", snapshot, "--db", source)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        binary = snapshot.read_bytes()
        enriched = self.run_cli("-m", "prebrief", "stats", "--snapshot-info", "--db", snapshot)
        self.assertEqual(enriched.returncode, 0, enriched.stderr)
        report = json.loads(enriched.stdout)
        self.assertEqual(report["snapshot"]["pending_events"], 1)
        self.stats.write_text(enriched.stdout, encoding="utf-8")
        result = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("decision handoff: 1 standing; pending projector events: 1", result.stdout)
        self.assertIn("Standing decisions in this snapshot may be stale.", result.stdout)
        self.assertNotIn("private-title", result.stdout)
        self.assertEqual(snapshot.read_bytes(), binary)

        del report["snapshot"]
        self.stats.write_text(json.dumps(report), encoding="utf-8")
        legacy = self.run_example()
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertIn("projection status unknown", legacy.stdout)

    def test_zero_is_not_freshness_and_malformed_snapshot_is_not_unknown(self):
        good = {"sampled_at_utc": "2026-12-19T08:00:00Z", "projector_cursor": 1, "pending_events": 0}
        stats = dict(STATS, current={"live_agents": 1, "standing_decisions": 2})
        self.stats.write_text(json.dumps(dict(stats, snapshot=good)), encoding="utf-8")
        clean = self.run_example()
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("decision handoff: 2 standing; pending projector events: 0", clean.stdout)
        self.assertIn("does not establish its freshness", clean.stdout)
        for invalid in (None, {"pending_events": 0}, dict(good, pending_events=False),
                        dict(good, projector_cursor=-1), dict(good, sampled_at_utc="synthetic-secret")):
            with self.subTest(snapshot=invalid):
                self.stats.write_text(json.dumps(dict(stats, snapshot=invalid)), encoding="utf-8")
                self.assert_failure("Invalid Prebrief report.")

    def test_rejects_list_rows_shape_and_inconsistent_counts_without_echoing_input(self):
        for raw in (
            json.dumps({"lanes": [{"name": "synthetic-secret"}], "skipped": 0}),
            json.dumps(dict(LANES, rows=["synthetic-secret"])),
            json.dumps(dict(LANES, total=99)),
            json.dumps(dict(LANES, schemaVersion=True)),
            json.dumps(dict(LANES, schemaVersion=2)),
            json.dumps(LANES)[:-1] + ', "total":3}',
            '{"synthetic-secret"',
        ):
            with self.subTest(raw=raw):
                self.lanes.write_text(raw, encoding="utf-8")
                self.assert_failure("Invalid Lane Manager report.")

    def test_missing_or_malformed_prebrief_count_does_not_look_like_zero(self):
        for stats in ({"current": {"live_agents": 0}},
                      {"current": {}, "last_24h": {}},
                      {"current": {"live_agents": False}, "last_24h": {}},
                      {"current": {"live_agents": -1}, "last_24h": {}}):
            with self.subTest(stats=stats):
                self.stats.write_text(json.dumps(stats), encoding="utf-8")
                self.assert_failure("Invalid Prebrief report.")
        self.stats.unlink()
        self.assert_failure("Invalid Prebrief report.")

    def assert_failure(self, label):
        result = self.run_example()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(label, result.stderr)
        self.assertNotIn("synthetic-secret", result.stderr)
        self.assertNotIn(str(self.root), result.stderr)

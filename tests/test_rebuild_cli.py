"""A failed rebuild reset must not separate the cursor from its projections."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prebrief import Store, make_decision, open_plan, project_events


class RebuildCli(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "example.db"
        store = Store(str(self.db))
        self.addCleanup(store.close)
        self.sql = store.execute_strict
        open_plan(store, "lead", "s", "example", kind="goal")
        make_decision(store, "lead", "s", "format", "CSV")
        self.assertEqual(project_events(store)["events"], 2)

    def run_cli(self, command, *args):
        return subprocess.run(
            [sys.executable, "-m", "prebrief.cli", command, "--db", str(self.db), *args],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", timeout=10,
        )

    def snapshot(self):
        return [self.sql(f"SELECT * FROM {table} ORDER BY rowid") for table in
                ("plan_node", "decision", "sqlite_sequence", "projector_state", "events")]

    def test_reset_failures_preserve_existing_rows_sequences_and_cursor(self):
        before = self.snapshot()
        for cause in ("DELETE ON decision", "UPDATE ON projector_state WHEN NEW.last_event_id=0"):
            with self.subTest(cause=cause):
                self.sql(f"CREATE TRIGGER stop_reset BEFORE {cause} "
                         "BEGIN SELECT RAISE(ABORT, 'reset failed'); END")
                result = self.run_cli("rebuild")
                self.sql("DROP TRIGGER stop_reset")
                self.assertEqual(result.returncode, 1, result)
                self.assertIn("rebuild failed:", result.stdout)
                self.assertIn("last_event_id=2", result.stdout)
                self.assertEqual(self.snapshot(), before)
        result = self.run_cli("rebuild")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("rebuilt: events=2", result.stdout)

    def test_replay_halt_is_reported_and_can_resume(self):
        self.sql("CREATE TRIGGER stop_replay BEFORE INSERT ON decision "
                 "BEGIN SELECT RAISE(ABORT, 'replay failed'); END")
        result = self.run_cli("rebuild")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("last_event_id=1", result.stdout)
        self.assertEqual(self.sql("SELECT title FROM plan_node"), [("example",)])
        self.assertEqual(self.sql("SELECT * FROM decision"), [])
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("project failed:", result.stdout)
        self.assertIn("last_event_id=1", result.stdout)
        self.assertEqual(self.sql("SELECT * FROM decision"), [])
        self.sql("DROP TRIGGER stop_replay")
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.sql("SELECT choice FROM decision"), [("CSV",)])

    def test_failed_log_scan_is_not_an_empty_queue(self):
        self.sql("ALTER TABLE events RENAME COLUMN payload TO legacy_payload")
        before = self.snapshot()
        for args in ((), ("--upto", "5")):
            with self.subTest(args=args):
                result = self.run_cli("project", *args)
                self.assertEqual(result.returncode, 1, result)
                self.assertIn("project failed:", result.stdout)
                self.assertIn("errors=1", result.stdout)
                self.assertIn("payload", result.stdout)
                self.assertEqual(self.snapshot(), before)
        self.sql("ALTER TABLE events RENAME COLUMN legacy_payload TO payload")
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("projected: events=0", result.stdout)

    def test_empty_store_requires_a_successful_cursor_initialization(self):
        self.sql("DELETE FROM events")
        self.sql("DELETE FROM projector_state")
        self.sql("CREATE TRIGGER stop_init BEFORE INSERT ON projector_state "
                 "BEGIN SELECT RAISE(ABORT, 'cursor init failed'); END")
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("cursor init failed", result.stdout)
        self.assertEqual(self.sql("SELECT * FROM projector_state"), [])
        self.sql("DROP TRIGGER stop_init")
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(self.sql("SELECT last_event_id FROM projector_state"), [(0,)])

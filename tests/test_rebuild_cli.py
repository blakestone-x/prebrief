"""A failed rebuild reset must not separate the cursor from its projections."""
import json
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
        self.store = store
        self.sql = store.execute_strict
        open_plan(store, "lead", "s", "example", kind="goal")
        make_decision(store, "lead", "s", "format", "CSV")
        self.assertEqual(project_events(store)["events"], 2)

    def run_cli(self, command, *args, db=None):
        return subprocess.run(
            [sys.executable, "-m", "prebrief.cli", command, "--db", str(self.db if db is None else db), *args],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PREBRIEF_DB": str(self.db), "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", timeout=10,
        )

    def snapshot(self):
        return [self.sql(f"SELECT * FROM {table} ORDER BY rowid") for table in
                ("plan_node", "decision", "sqlite_sequence", "projector_state", "events")]

    def test_invalid_cursor_neither_replays_events_nor_reports_empty_success(self):
        self.sql("UPDATE decision SET choice='local edit'")
        for cursor in (-1, 1.5, 99):
            with self.subTest(cursor=cursor):
                self.sql("UPDATE projector_state SET last_event_id=?", (cursor,))
                before = self.snapshot()
                report = self.run_cli("doctor", "--json")
                self.assertEqual(report.returncode, 1, report)
                checks = {c["check"]: c for c in json.loads(report.stdout)["checks"]}
                self.assertEqual(checks["projector.cursor"]["status"], "error")
                result = self.run_cli("project")
                self.assertEqual(result.returncode, 1, result)
                self.assertIn("projector cursor", result.stderr)
                self.assertIn("last_event_id=None", result.stdout)
                self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.run_cli("rebuild").returncode, 0)
        self.assertEqual(self.sql("SELECT last_event_id FROM projector_state"), [(2,)])
        self.assertEqual(self.sql("SELECT choice FROM decision"), [("CSV",)])

    def test_cursor_must_name_an_event_even_in_a_sparse_log(self):
        self.sql("INSERT INTO events(id,kind) VALUES(4,'observation')")
        self.sql("UPDATE projector_state SET last_event_id=3")
        before = self.snapshot()
        report = self.run_cli("doctor", "--json")
        self.assertEqual(report.returncode, 1, report)
        check = next(c for c in json.loads(report.stdout)["checks"]
                     if c["check"] == "projector.cursor")
        self.assertEqual(check["status"], "error")
        self.assertIn("missing event 3", check["detail"])
        self.assertIn("back up", check["fix"])
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 1, result)
        self.assertIn("missing event 3", result.stderr)
        self.assertIn("last_event_id=None", result.stdout)
        self.assertEqual(self.snapshot(), before)

        # The gap itself is legal. Only a cursor pointing into it is not.
        self.sql("UPDATE projector_state SET last_event_id=2")
        self.assertEqual(self.run_cli("doctor").returncode, 0)
        result = self.run_cli("project")
        self.assertEqual(result.returncode, 0, result)
        self.assertIn("events=1", result.stdout)
        self.assertIn("last_event_id=4", result.stdout)

    def test_missing_log_does_not_reset_projections_or_create_a_replacement(self):
        before = self.snapshot()
        self.sql("ALTER TABLE events RENAME TO saved_events")
        for command in ("rebuild", "project"):
            result = self.run_cli(command)
            self.assertEqual(result.returncode, 1, result)
            self.assertIn("no such table: events", result.stderr)
            self.assertEqual(self.sql("SELECT name FROM sqlite_master WHERE name='events'"), [])
        self.sql("ALTER TABLE saved_events RENAME TO events")
        self.assertEqual(self.snapshot(), before)

    def test_empty_override_never_replays_default_and_typo_never_creates_store(self):
        self.sql("UPDATE decision SET choice='local edit'")
        before = self.snapshot()
        typo = self.db.parent / "missing" / "store.db"
        for command in ("rebuild", "project"):
            for path in ("", str(typo)):
                result = self.run_cli(command, db=path)
                self.assertEqual(result.returncode, 1, result)
                self.assertNotIn("Traceback", result.stderr)
                self.assertFalse(typo.parent.exists())
                self.assertEqual(self.snapshot(), before)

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

    def test_project_and_rebuild_do_not_invent_rows_from_damaged_events(self):
        malformed = make_decision(self.store, "editor", "s", "Damaged decision", "draft")
        non_object = self.store.event("plan.open", "editor", "s", ["list, not an object"])
        missing = self.store.event("claim.assert", "editor", "s", {"subject": "Damaged claim"})
        unknown = self.store.event("observation", "editor", "s", {"ignored": True})
        ended = self.store.event("session.end", "editor", "s", {})
        last = make_decision(self.store, "editor", "s", "Working copy format", "CSV")
        self.sql("UPDATE events SET payload=? WHERE id=?", ('{"fictional marker"', malformed))
        self.sql("UPDATE events SET payload=NULL WHERE id=?", (missing,))
        self.sql("UPDATE events SET payload='{' WHERE id=?", (unknown,))

        log = self.sql("SELECT * FROM events ORDER BY id")
        for command in ("project", "rebuild"):
            with self.subTest(command=command):
                result = self.run_cli(command)
                self.assertEqual(result.returncode, 0, result)
                self.assertIn("skipped=4", result.stdout)
                self.assertIn("dead_letter=3", result.stdout)
                self.assertIn(f"last_event_id={last}", result.stdout)
                for rejected in (malformed, non_object, missing):
                    self.assertIn(f"event {rejected} dead-lettered: invalid event payload",
                                  result.stderr)
                self.assertNotIn("fictional marker", result.stderr)
                self.assertNotIn(f"event {unknown} dead-lettered", result.stderr)
                self.assertEqual(self.sql("SELECT status FROM awareness WHERE agent_id='editor'"),
                                 [("idle",)])
                self.assertEqual(self.sql("SELECT last_event_id FROM projector_state"), [(last,)])
                self.assertEqual(self.sql("SELECT id FROM decision ORDER BY id"), [(2,), (last,)])
                self.assertEqual(self.sql("SELECT id FROM plan_node"), [(1,)])
                claim_tables = self.sql("SELECT name FROM sqlite_master WHERE type='table' "
                                        "AND name IN ('claim', 'claims')")
                for (table,) in claim_tables:
                    self.assertEqual(self.sql(f"SELECT count(*) FROM {table}"), [(0,)])
                self.assertEqual(self.sql("SELECT * FROM events ORDER BY id"), log)
                self.assertEqual(self.sql("SELECT payload FROM events WHERE id=?", (ended,)),
                                 [('{}',)])

                brief = self.run_cli("brief")
                self.assertEqual(brief.returncode, 0, brief)
                self.assertIn(f"d{last} [Working copy format] CSV", brief.stdout)
                self.assertNotIn(f"d{malformed} []", brief.stdout)
                self.assertNotIn(f'build:{non_object} ""', brief.stdout)
                if command == "project":
                    # Simulate a row left by an older projector. Incremental
                    # projection cannot repair history; rebuild should.
                    self.sql("INSERT INTO decision(id,subject,choice,status) "
                             "VALUES (?, '', '', 'standing')", (malformed,))
                    quiet = self.run_cli("project")
                    self.assertEqual(quiet.returncode, 0, quiet)
                    self.assertIn("events=0", quiet.stdout)
                    self.assertEqual(self.sql("SELECT subject FROM decision WHERE id=?",
                                              (malformed,)), [("",)])
        again = self.run_cli("project")
        self.assertEqual(again.returncode, 0, again)
        self.assertIn("events=0", again.stdout)
        self.assertNotIn("dead_letter=", again.stdout)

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

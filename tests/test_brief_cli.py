"""Operator briefs inspect existing snapshots rather than initializing them."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from prebrief import (Store, make_decision, open_plan, project_events, set_plan_status,
                      supersede_decision)
from prebrief.brief import BUDGET_CHARS
from prebrief.client import register, traverse
from prebrief.inject import BUDGET, TRUST_FOOTER


class BriefCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.default = self.root / "missing" / "fleet.db"

    def brief(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "prebrief.cli", "brief", *args],
            env={**os.environ, "PREBRIEF_DB": str(self.default), "PYTHONIOENCODING": "utf-8"},
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, encoding="utf-8", timeout=10,
        )

    def test_no_false_empty_fleet_or_implicit_setup(self):
        legacy = self.root / "legacy.db"
        conn = sqlite3.connect(legacy)
        conn.execute("CREATE TABLE decision (id INTEGER PRIMARY KEY)")
        conn.close()
        before = legacy.read_bytes()
        for flags in [(), ("--db", ""), ("--db", str(legacy))]:
            with self.subTest(flags=flags):
                result = self.brief(*flags)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("prebrief brief:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(self.default.parent.exists())
        self.assertEqual(legacy.read_bytes(), before)

    def test_operator_refuses_failed_sections_without_changing_first_contact_fallback(self):
        for table, column, section in (
            ("awareness", "updated_at", "fleet presence"),
            ("events", "payload", "recent traversal observations"),
        ):
            with self.subTest(section=section):
                db = self.root / f"synthetic-{table}.db"
                with closing(Store(str(db))) as store:
                    register(store, "sample-agent", "s", "builder", "review sample", "demo")
                    traverse(store, "sample-agent", "synthetic test question", [], project="demo")
                with closing(sqlite3.connect(db)) as conn:
                    # Preserve the schema names so this fails during the actual
                    # section read, not the upfront missing-column check.
                    columns = [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]
                    fields = [
                        f"abs(-9223372036854775808) AS {col}" if col == column else col
                        for col in columns
                    ]
                    conn.execute(f"ALTER TABLE {table} RENAME TO fixture_source")
                    conn.execute(f"CREATE VIEW {table} AS SELECT {', '.join(fields)} FROM fixture_source")
                    conn.execute("PRAGMA journal_mode=DELETE")
                before = db.read_bytes()

                failed = self.brief("--db", str(db), "--project", "demo")
                self.assertEqual(failed.returncode, 1, failed.stdout)
                self.assertEqual(failed.stdout, "")
                self.assertIn(f"could not read {section}; run prebrief doctor", failed.stderr)
                for hidden in (str(db), "integer overflow", "SELECT", "fixture_source", "Traceback"):
                    self.assertNotIn(hidden, failed.stderr)

                preview = subprocess.run(
                    [sys.executable, "-m", "prebrief", "payload", "reviewer", "s",
                     "--preview", "--db", str(db), "--project", "demo"],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True,
                    encoding="utf-8", timeout=10,
                )
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertIn("-- HOW TO GO DEEPER (project-scoped APIs) --", preview.stdout)
                self.assertIn("integer overflow", preview.stderr)
                if table == "awareness":
                    self.assertIn("1x :: synthetic test question", preview.stdout)
                    self.assertIn("-- LIVE AGENTS (0) --", preview.stdout)
                else:
                    self.assertIn("-- LIVE AGENTS (1) --", preview.stdout)
                    self.assertNotIn("synthetic test question", preview.stdout)
                self.assertEqual(db.read_bytes(), before)
                self.assertFalse(list(self.root.glob(f"synthetic-{table}.db-*")))

    def test_shared_build_counts_only_visible_steps_in_fresh_handoff(self):
        db = self.root / "scoped-builds.db"
        with closing(Store(str(db))) as store:
            shared = open_plan(store, "lead", "s", "Shared review", project="source", shared=1)
            hidden_only = open_plan(store, "lead", "s", "Shared with hidden work",
                                    project="source", shared=1)
            step = open_plan(store, "lead", "s", "Public step", kind="step",
                             root_id=shared, project="source", shared=1)
            open_plan(store, "lead", "s", "Private done", kind="step",
                      root_id=shared, project="source", status="done")
            open_plan(store, "lead", "s", "Private blocked", kind="step",
                      root_id=hidden_only, project="source", status="blocked")
            self.assertGreater(step, 0)
            self.assertEqual(project_events(store)["errors"], 0)

        env = {**os.environ, "PREBRIEF_DB": str(self.default), "PYTHONIOENCODING": "utf-8"}
        recipient = subprocess.run(
            [sys.executable, "-m", "prebrief", "payload", "fresh-reviewer", "s",
             "--preview", "--db", str(db), "--project", "reader"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True, encoding="utf-8", timeout=10, env=env,
        )
        self.assertEqual(recipient.returncode, 0, recipient.stderr)
        self.assertIn(f'[from project:source] build:{shared} "Shared review" '
                      'open=1 done=0 claimed=0 blocked=0', recipient.stdout)
        self.assertIn(f'build:{hidden_only} "Shared with hidden work" '
                      'open=0 done=0 claimed=0 blocked=0', recipient.stdout)

        for flags in ((), ("--project", "source")):
            operator = self.brief("--db", str(db), *flags)
            self.assertEqual(operator.returncode, 0, operator.stderr)
            self.assertIn(f'build:{shared} "Shared review" open=1 done=1 claimed=0 blocked=0',
                          operator.stdout)
            self.assertIn(f'build:{hidden_only} "Shared with hidden work" '
                          'open=0 done=0 claimed=0 blocked=1', operator.stdout)

    def test_empty_valid_store_is_not_a_read_failure(self):
        db = self.root / "empty.db"
        Store(str(db)).close()
        result = self.brief("--db", str(db), "--project", "demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-- LIVE AGENTS (0) --", result.stdout)
        self.assertIn("(watermark 0)", result.stderr)

    def test_first_contact_keeps_complete_guidance_in_a_busy_fleet(self):
        db = self.root / "busy.db"
        with closing(Store(str(db))) as store:
            for n in range(8):
                register(store, f"worker-{n}-" + "w" * 500, "s", "builder",
                         "synthetic pottery review", "demo")
            for n in range(5):
                open_plan(store, "lead", "s", f"Firing plan {n} " + "g" * 250, project="demo")
            make_decision(store, "lead", "s", "internal", "other-project-marker", project="other")
            project_events(store)

        brief = self.brief("--db", str(db), "--project", "demo")
        self.assertEqual(brief.returncode, 0, brief.stderr)
        self.assertLessEqual(len(brief.stdout.rstrip("\n")), BUDGET_CHARS)
        self.assertIn("-- HOW TO GO DEEPER (project-scoped APIs) --", brief.stdout)
        self.assertIn("raw inspection requires project/shared predicates.", brief.stdout)
        self.assertIn("(truncated at budget)", brief.stdout)

        before = db.read_bytes()
        args = [sys.executable, "-m", "prebrief", "payload", "new-reviewer", "s",
                "--db", str(db), "--project", "demo"]
        for flags in (["--preview"], []):
            payload = subprocess.run(
                args + flags, cwd=Path(__file__).resolve().parents[1],
                capture_output=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(payload.returncode, 0, payload.stderr)
            body = payload.stdout.rstrip("\n")
            self.assertLessEqual(len(body), BUDGET)
            self.assertIn("raw inspection requires project/shared predicates.", body)
            self.assertIn("(truncated at budget)", body)
            self.assertNotIn("other-project-marker", body)
            self.assertTrue(body.endswith(TRUST_FOOTER))
            if flags:
                self.assertEqual(db.read_bytes(), before)
        with closing(sqlite3.connect(db)) as conn:
            refs = conn.execute("SELECT item_ref FROM delivery WHERE agent_id='new-reviewer'").fetchall()
        self.assertIn(("manual",), refs)
        # Five capped build lines fit the deterministic delta, without curation.
        next_turn = subprocess.run(
            args, cwd=Path(__file__).resolve().parents[1],
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(next_turn.returncode, 0, next_turn.stderr)
        self.assertIn("NEW BUILD", next_turn.stdout)
        self.assertNotIn("-- HOW TO GO DEEPER", next_turn.stdout)
        self.assertNotIn("other-project-marker", next_turn.stdout)


    def test_risk_surface_uses_recent_scoped_tool_and_path_events(self):
        db = self.root / "risk.db"
        now = time.time()
        recent_iso = (datetime.fromtimestamp(now, timezone.utc) - timedelta(hours=1)).isoformat()
        with closing(Store(str(db))) as store:
            def insert_tool(tool, project, stamps, error_count):
                for n, stamp in enumerate(stamps):
                    store.execute_strict(
                        "INSERT INTO tool_events(tool,path,is_error,ts,project) VALUES(?,?,?,?,?)",
                        (tool, f"notes/{tool}.txt", n < error_count, stamp, project),
                    )

            insert_tool("legacy", "demo", [now - 90000] * 25, 25)
            insert_tool("future", "demo", [now + 3600] * 25, 25)
            insert_tool("wrong-clock", "demo", ["invalid"] * 25, 25)
            insert_tool("out-of-scope", "other", [now - 60] * 25, 25)
            insert_tool("recent", "demo", [now - 60] * 11 + [recent_iso] * 9, 2)
            insert_tool("recent", "demo", [now - 90000, now + 3600, "invalid"], 3)
            insert_tool("small-sample", "demo", [now - 60] * 9, 9)

        snapshot = db.read_bytes()
        result = self.brief("--db", str(db), "--project", "demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-- RISK SURFACE (24h) --", result.stdout)
        self.assertIn("tool recent: err 0.1 over n=20", result.stdout)
        self.assertIn("path notes/recent.txt: err 0.1 over 20 touches", result.stdout)
        for name in ("legacy", "future", "wrong-clock", "out-of-scope", "small-sample"):
            self.assertNotIn(f"tool {name}:", result.stdout)
            self.assertNotIn(f"path notes/{name}.txt:", result.stdout)
        self.assertEqual(db.read_bytes(), snapshot)

    def test_attention_cap_ignores_ordinary_and_blank_observations(self):
        db = self.root / "questions.db"
        with closing(Store(str(db))) as store:
            traverse(store, "sam", "Which glaze is ready?", [], project="demo")
            traverse(store, "lee", " Which glaze is ready? ", [], project="demo")
            traverse(store, "kim", "Other project question", [], project="other")
            for n in range(211):
                payload = ({"status": "ready", "n": n} if n % 2 else
                           {"traversal": True, "q": "\u3000\t ", "n": n})
                store.event("observation", "notes", "s", payload, project="demo")
            store.event("observation", "malformed", "s", {}, project="demo")
            store.execute_strict("UPDATE events SET payload='{' WHERE actor='malformed'")
        snapshot = db.read_bytes()
        result = self.brief("--db", str(db), "--project", "demo")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("FLEET ATTENTION", result.stdout)
        self.assertIn("2x :: Which glaze is ready?", result.stdout)
        self.assertNotIn("Other project question", result.stdout)
        self.assertEqual(db.read_bytes(), snapshot)

    def test_explicit_db_sees_wal_and_preserves_scope(self):
        db = self.root / "fleet snapshot.db"
        store = Store(str(db))
        self.addCleanup(store.close)
        for project in ("billing", "docs"):
            make_decision(store, "agent", "s", "format", project + "-only", project=project)
        project_events(store)
        result = self.brief("--db", str(db), "--project", "billing")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("billing-only", result.stdout)
        self.assertNotIn("docs-only", result.stdout)
        self.assertIn("(watermark 1)", result.stderr)
        self.assertFalse(self.default.parent.exists())
        self.default = db
        result = self.brief()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("billing-only", result.stdout)
        self.assertIn("docs-only", result.stdout)
        self.assertIn("(watermark 2)", result.stderr)

    def test_operator_brief_labels_pending_projection_without_leaking_other_projects(self):
        source = self.root / "source-fleet.db"
        db = self.root / "saved-fleet.db"
        with closing(Store(str(source))) as store:
            decision = make_decision(store, "lead", "s", "Card stock", "Heavy",
                                     project="print", shared=1)
            project_events(store)
            store.event("observation", "other-lead", "s",
                        {"status": "unrelated"}, project="private-project")
            retirement = supersede_decision(store, "lead", "s", decision,
                                            reason="private reason", project="print")

        def backup(dest):
            result = subprocess.run(
                [sys.executable, "-m", "prebrief", "backup", str(dest), "--db", str(source)],
                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

        backup(db)
        before = db.read_bytes()
        global_brief = self.brief("--db", str(db))
        own_brief = self.brief("--db", str(db), "--project", "print")
        peer_brief = self.brief("--db", str(db), "--project", "review")
        for result in (global_brief, own_brief, peer_brief):
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("[Card stock] Heavy", result.stdout, "projection was not folded yet")
            self.assertNotIn("private-project", result.stdout)
            self.assertNotIn("private reason", result.stdout)
        self.assertIn("Projection lag: 2 events pending", global_brief.stdout)
        self.assertIn("Projection lag: 1 event pending in this project", own_brief.stdout)
        self.assertIn(f"(watermark {retirement})", own_brief.stderr)
        self.assertIn("No events pending projection in this project", peer_brief.stdout)
        self.assertIn("Shared projections may lag events from other projects.", peer_brief.stdout)
        self.assertNotIn("Projection lag:", peer_brief.stdout)
        self.assertEqual(db.read_bytes(), before)
        self.assertFalse(list(self.root.glob("saved-fleet.db-*")))

        with closing(Store(str(source))) as store:
            project_events(store)
        next_backup = self.root / "projected-fleet.db"
        backup(next_backup)
        current = self.brief("--db", str(next_backup), "--project", "print")
        self.assertNotIn("[Card stock] Heavy", current.stdout)
        self.assertNotIn("Projection lag:", current.stdout)

    def test_invalid_projector_cursor_warns_without_reporting_zero_or_writing(self):
        db = self.root / "unknown.db"
        with closing(Store(str(db))) as store:
            make_decision(store, "lead", "s", "Card stock", "Heavy", project="print")
            project_events(store)
            store.execute_strict("UPDATE projector_state SET last_event_id=99")
        before = db.read_bytes()
        result = self.brief("--db", str(db), "--project", "print")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Projection freshness unavailable", result.stdout)
        self.assertIn("[Card stock] Heavy", result.stdout)
        self.assertNotIn("No events pending", result.stdout)
        self.assertNotIn("99", result.stderr)
        self.assertEqual(db.read_bytes(), before)

    def test_active_build_shows_claimed_and_blocked_work(self):
        db = self.root / "plans.db"
        store = Store(str(db))
        self.addCleanup(store.close)
        root = open_plan(store, "lead", "s", "Review demo", project="sample")
        empty = open_plan(store, "lead", "s", "No steps yet", project="sample")
        for action in ("claim", "block", "done", None):
            node = open_plan(store, "lead", "s", f"Example step {action}", kind="step",
                             root_id=root, project="sample")
            if action:
                set_plan_status(store, "lead", "s", node, action,
                                owner="reviewer", project="sample")
        project_events(store)
        result = self.brief("--db", str(db), "--project", "sample")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'build:{root} "Review demo" open=1 done=1 claimed=1 blocked=1',
                      result.stdout)
        self.assertIn(f'build:{empty} "No steps yet" open=0 done=0 claimed=0 blocked=0',
                      result.stdout)


    def test_attention_displays_only_recent_questions_in_the_selected_project(self):
        db = self.root / "attention.db"
        now = time.time()
        east = timezone(timedelta(hours=5, minutes=30))
        with closing(Store(str(db))) as store:
            for question, stamp, project in (
                ("recent question", now - 60, "alpha"),
                ("recent question", datetime.fromtimestamp(now - 3600, east).isoformat(), "alpha"),
                ("stale ISO question", datetime.fromtimestamp(now - 90000, east).isoformat(), "alpha"),
                ("future epoch question", now + 3600, "alpha"),
                ("future ISO question", datetime.fromtimestamp(now + 3600, east).isoformat(), "alpha"),
                ("malformed timestamp question", "not a date", "alpha"),
                ("different project question", now - 60, "beta"),
            ):
                store.execute_strict(
                    "INSERT INTO events(kind, ts, payload, project) VALUES('observation', ?, ?, ?)",
                    (stamp, json.dumps({"traversal": True, "q": question}), project))
        before = db.read_bytes()
        result = self.brief("--db", str(db), "--project", "alpha")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-- FLEET ATTENTION (most-asked, 24h) --", result.stdout)
        self.assertIn("2x :: recent question", result.stdout)
        self.assertNotIn("stale ISO question", result.stdout)
        self.assertNotIn("future epoch question", result.stdout)
        self.assertNotIn("future ISO question", result.stdout)
        self.assertNotIn("malformed timestamp question", result.stdout)
        self.assertNotIn("different project question", result.stdout)
        self.assertEqual(db.read_bytes(), before)

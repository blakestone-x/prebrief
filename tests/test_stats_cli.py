"""Offline aggregate stats against synthetic snapshots only."""
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from prebrief import Store, cli, compose, make_decision, project_events
from prebrief.client import end, heartbeat, register, tools, traverse


class StatsCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "test snapshot.db"

    def stats(self, *args, expected=0):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, HOME=str(self.root), PREBRIEF_DB=str(self.db)), \
                patch.object(cli, "_assess_local") as model, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main(["stats", *args])
        model.assert_not_called()
        self.assertFalse((self.root / ".prebrief").exists())
        self.assertEqual(code, expected, err.getvalue())
        if expected:
            self.assertEqual(out.getvalue(), "")
            self.assertIn("prebrief stats:", err.getvalue())
        else:
            return json.loads(out.getvalue())

    def test_aggregate_without_question_text_or_writes(self):
        store = Store(str(self.db))
        self.addCleanup(store.close)
        register(store, "a", "s", "test", "sample")
        traverse(store, "b", "private question", [], project="other")
        traverse(store, "old", "expired", [])
        store.execute_strict("UPDATE events SET ts=0 WHERE actor='old'")
        tools(store, "s", [{"tool": "read"}, {"tool": "read", "is_error": True}])
        for item in ("x", "y"):
            store.execute_strict(
                "INSERT INTO delivery(agent_id,item_ref,delivered_at) VALUES('a',?,?)",
                (item, time.time()))
        before = store.execute_strict("PRAGMA data_version")
        self.assertEqual(self.stats(), {
            "last_24h": {"sessions_started": 1, "deliveries": 2,
                         "distinct_recipients": 1, "traversals": 1,
                         "tool_events": 2, "tool_errors": 1},
            "current": {"standing_decisions": 0, "live_agents": 1},
        })
        self.assertEqual(store.execute_strict("PRAGMA data_version"), before)

    def test_snapshot_info_reports_real_pending_events_and_preserves_default_json(self):
        store = Store(str(self.db))
        self.addCleanup(store.close)

        def count_cli(db, *flags):
            return subprocess.run(
                [sys.executable, "-m", "prebrief", "stats", "--db", str(db), *flags],
                cwd=Path(__file__).resolve().parents[1], encoding="utf-8",
                capture_output=True, timeout=10,
            )

        first = make_decision(store, "demo", "s", "synthetic-title", "synthetic-choice")
        self.assertEqual(make_decision(store, "demo", "s", "synthetic-title", "synthetic-choice"), first)
        second = make_decision(store, "demo", "s", "another-title", "another-choice")
        self.assertGreater(second, first + 1)  # dedup consumes an ID without adding a row
        self.assertEqual(project_events(store, upto=first)["last_event_id"], first)
        snapshot = self.root / "scratch-copy.db"
        # The actual backup command materializes committed WAL state without sidecars.
        backup = subprocess.run(
            [sys.executable, "-m", "prebrief", "backup", str(snapshot), "--db", str(self.db)],
            cwd=Path(__file__).resolve().parents[1], encoding="utf-8",
            capture_output=True, timeout=10,
        )
        self.assertEqual(backup.returncode, 0, backup.stderr)
        before = snapshot.read_bytes()
        plain = count_cli(snapshot)
        enriched = count_cli(snapshot, "--snapshot-info")
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertEqual(enriched.returncode, 0, enriched.stderr)
        self.assertNotIn("synthetic-", enriched.stdout)
        report = json.loads(enriched.stdout)
        info = report.pop("snapshot")
        self.assertEqual(report, json.loads(plain.stdout))
        self.assertEqual(report["current"]["standing_decisions"], 1)
        self.assertEqual(info["projector_cursor"], first)
        self.assertEqual(info["pending_events"], 1)
        reported = datetime.fromisoformat(info["sampled_at_utc"].replace("Z", "+00:00"))
        self.assertEqual(reported.tzinfo, timezone.utc)
        self.assertLess(abs(time.time() - reported.timestamp()), 60)
        self.assertEqual(snapshot.read_bytes(), before)
        self.assertFalse(list(self.root.glob("scratch-copy.db-*")))

        self.assertEqual(project_events(store)["last_event_id"], second)
        after = count_cli(self.db, "--snapshot-info")
        self.assertEqual(after.returncode, 0, after.stderr)
        projected = json.loads(after.stdout)
        self.assertEqual(projected["snapshot"]["pending_events"], 0)
        self.assertEqual(projected["snapshot"]["projector_cursor"], second)
        self.assertEqual(projected["current"]["standing_decisions"], 2)

    def test_snapshot_counts_and_cursor_are_pinned_across_a_concurrent_projection(self):
        writer = Store(str(self.db))
        self.addCleanup(writer.close)
        event = make_decision(writer, "demo", "s", "example", "choice")
        inspect = cli._stats_snapshot_info

        def project_then_inspect(reader, now):
            self.assertEqual(project_events(writer)["last_event_id"], event)
            return inspect(reader, now)

        with patch.object(cli, "_stats_snapshot_info", side_effect=project_then_inspect):
            sampled = self.stats("--snapshot-info")
        self.assertEqual(sampled["current"]["standing_decisions"], 0)
        self.assertEqual(sampled["snapshot"]["projector_cursor"], 0)
        self.assertEqual(sampled["snapshot"]["pending_events"], 1)
        later = self.stats("--snapshot-info")
        self.assertEqual(later["current"]["standing_decisions"], 1)
        self.assertEqual(later["snapshot"]["projector_cursor"], event)
        self.assertEqual(later["snapshot"]["pending_events"], 0)

    def test_snapshot_info_refuses_to_call_an_invalid_cursor_current(self):
        store = Store(str(self.db))
        self.addCleanup(store.close)
        first = make_decision(store, "demo", "s", "first", "decision")
        make_decision(store, "demo", "s", "first", "decision")
        second = make_decision(store, "demo", "s", "second", "decision")
        self.assertGreater(second, first + 1)
        project_events(store)
        for cursor in (first + 1, second + 1, "malformed"):
            with self.subTest(cursor=cursor):
                store.execute_strict("UPDATE projector_state SET last_event_id=?", (cursor,))
                self.stats("--snapshot-info", expected=1)

    def test_only_content_counts_toward_deliveries_and_recipients(self):
        store = Store(str(self.db))
        self.addCleanup(store.close)
        compose(store, "empty", "s")
        day = self.stats()["last_24h"]
        self.assertEqual((day["deliveries"], day["distinct_recipients"]), (0, 0))
        self.assertEqual(cli._assess_stats(store)["deliveries"], [(0, 0)])

        make_decision(store, "lead", "s", "format", "CSV")
        make_decision(store, "lead", "s", "units", "metric")
        project_events(store)
        compose(store, "reader", "s")
        day = self.stats()["last_24h"]
        self.assertEqual((day["deliveries"], day["distinct_recipients"]), (2, 1))
        self.assertEqual(cli._assess_stats(store)["deliveries"], [(2, 1)])

    def test_missing_and_partial_stores_fail_without_setup(self):
        missing = self.root / "missing" / "test.db"
        self.stats("--db", str(missing), expected=1)
        self.assertFalse(missing.parent.exists())
        sqlite3.connect(self.db).close()
        self.stats(expected=1)
        self.assertEqual(self.db.read_bytes(), b"")

    def test_failed_query_does_not_look_like_zero(self):
        Store(str(self.db)).close()
        with patch("prebrief.store.missing_columns", return_value=[]), \
                patch.object(Store, "execute_strict", side_effect=sqlite3.Error("failed")):
            self.stats("--db", str(self.db), expected=1)

    def test_mixed_timestamps_are_counted_per_row_not_by_latest_type(self):
        store = Store(str(self.db))
        self.addCleanup(store.close)
        now = 1800000000
        local = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now - 3600))
        utc = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 7200))
        old = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 90000))
        stamps = [now, now - 86400, now + 1, local, utc, old, "invalid"]
        for i, stamp in enumerate(stamps):
            store.execute_strict("INSERT INTO events(kind, ts) VALUES('session.start', ?)",
                                 (stamp,))
            store.execute_strict("INSERT INTO tool_events(ts, is_error) VALUES(?, 1)",
                                 (stamps[-1-i],))
            store.execute_strict("INSERT INTO delivery(agent_id,item_ref,delivered_at) "
                                 "VALUES(?, 'item', ?)", (str(i), stamp))
            store.execute_strict("INSERT INTO events(kind, ts, payload) "
                                 "VALUES('observation', ?, ?)",
                                 (stamp, json.dumps({"traversal": True, "q": str(i)})))
        with patch.object(time, "time", return_value=now):
            day = self.stats()["last_24h"]
            self.assertEqual(day, dict.fromkeys(day, 3))
            self.assertEqual(cli._assess_stats(store)["top_asked"],
                             [("0", 1), ("3", 1), ("4", 1)])

    def test_legacy_text_column_respects_offsets_and_numeric_strings(self):
        store = Store(str(self.db))
        self.addCleanup(store.close)
        store.execute_strict("ALTER TABLE tool_events RENAME COLUMN ts TO old_ts")
        store.execute_strict("ALTER TABLE tool_events ADD COLUMN ts TEXT")
        for stamp in ("2027-01-15T13:00:00+06:00", "2027-01-14T03:00:00-06:00",
                      "1800000000", "1799913600", "invalid"):
            store.execute_strict("INSERT INTO tool_events(ts) VALUES(?)", (stamp,))
        # 2027-01-15 08:00 UTC. Both offset stamps are inside the window.
        with patch.object(time, "time", return_value=1800000000):
            self.assertEqual(self.stats()["last_24h"]["tool_events"], 3)

    def test_delayed_projection_preserves_newer_heartbeat_until_a_new_session_end(self):
        def run(cmd, db, *args):
            result = subprocess.run(
                [sys.executable, "-m", "prebrief", cmd, "--db", str(db), *args],
                cwd=Path(__file__).resolve().parents[1], encoding="utf-8",
                capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        for stamp_kind in ("epoch", "legacy"):
            with self.subTest(stamp_kind=stamp_kind):
                db = self.root / f"{stamp_kind}.db"
                with contextlib.closing(Store(str(db))) as store:
                    register(store, "reviewer", "s", "reviewer", "check glaze", "demo")
                    end(store, "reviewer", "s", "demo")
                    old = time.time() - 3600
                    if stamp_kind == "legacy":
                        old = datetime.fromtimestamp(old, timezone.utc).isoformat()
                    store.execute_strict("UPDATE events SET ts=?", (old,))
                    heartbeat(store, "reviewer", ["glaze.txt"], project="demo")
                    before = store.execute_strict(
                        "SELECT task_head, files_hot, status, updated_at, project FROM awareness")
                    self.assertEqual(before[0][:3], ("check glaze", '["glaze.txt"]', "active"))
                    self.assertEqual(json.loads(run("stats", db))["current"]["live_agents"], 1)

                    folded = run("project", db)
                    self.assertIn("events=2", folded)
                    self.assertIn("last_event_id=2", folded)
                    self.assertEqual(json.loads(run("stats", db))["current"]["live_agents"], 1)
                    self.assertEqual(store.execute_strict(
                        "SELECT task_head, files_hot, status, updated_at, project FROM awareness"), before)
                    self.assertIn("reviewer [reviewer/active] check glaze",
                                  run("brief", db, "--project", "demo"))

                    rebuilt = self.root / f"rebuild-{stamp_kind}.db"
                    run("backup", db, str(rebuilt))
                    self.assertIn("events=2", run("rebuild", rebuilt))
                    self.assertEqual(json.loads(run("stats", rebuilt))["current"]["live_agents"], 0)
                    with contextlib.closing(sqlite3.connect(rebuilt)) as restored:
                        self.assertEqual(restored.execute("SELECT status, files_hot FROM awareness").fetchall(),
                                         [("idle", "[]")])

                    newer = store.event("session.end", "reviewer", "s", {"note": "new end"}, project="demo")
                    self.assertGreater(newer, 2)
                    self.assertIn(f"last_event_id={newer}", run("project", db))
                    self.assertEqual(json.loads(run("stats", db))["current"]["live_agents"], 0)
                    self.assertEqual(store.execute_strict("SELECT status FROM awareness"), [("idle",)])

    def test_live_agents_filter_and_rank_mixed_heartbeats(self):
        from prebrief.brief import full_brief

        store = Store(str(self.db))
        self.addCleanup(store.close)
        now = 1800000000  # 2027-01-15 08:00 UTC
        rows = [
            ("latest", now), ("older", "2027-01-15T13:59:00+06:00"),
            ("cutoff", "2027-01-15T07:45:00Z"), ("expired", now - 901),
            ("future", now + 1), ("bad", "invalid"), ("missing", None),
        ]
        for agent, stamp in rows:
            store.execute_strict(
                "INSERT INTO awareness(agent_id,updated_at) VALUES(?,?)", (agent, stamp))
        with patch.object(time, "time", return_value=now):
            self.assertEqual(self.stats()["current"]["live_agents"], 2)
            self.assertEqual(cli._assess_stats(store)["live_agents"], [(2,)])
            brief, _ = full_brief(store)
            self.assertIn("LIVE AGENTS (2)", brief)
            self.assertLess(brief.index("latest ["), brief.index("older ["))

"""Offline aggregate stats against synthetic snapshots only."""
import contextlib
import io
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from prebrief import Store, cli
from prebrief.client import register, tools, traverse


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

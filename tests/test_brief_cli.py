"""Operator briefs inspect existing snapshots rather than initializing them."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from prebrief import Store, make_decision, project_events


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

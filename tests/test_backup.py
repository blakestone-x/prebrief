"""CLI snapshots of synthetic stores, including uncheckpointed commits."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from prebrief import Store, compose, make_decision, project_events


class BackupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "source #1.db"
        self.dest = self.root / "snapshot.db"

    def backup(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "prebrief.cli", "backup", str(self.dest), *args],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PREBRIEF_DB": str(self.source), "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", timeout=10,
        )

    def test_live_wal_snapshot_includes_projections_ledger_and_pending_events(self):
        store = Store(str(self.source))
        self.addCleanup(store.close)
        store.execute_strict("PRAGMA wal_autocheckpoint=0")
        store.execute_strict("PRAGMA wal_checkpoint(TRUNCATE)")
        make_decision(store, "lead", "s", "format", "CSV", project="alpha")
        project_events(store)
        compose(store, "reviewer", "s", project="alpha")
        make_decision(store, "lead", "s", "format", "JSON", project="beta")
        self.assertGreater(Path(str(self.source) + "-wal").stat().st_size, 0)
        result = self.backup()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("all projects", result.stdout)
        self.assertFalse(Path(str(self.dest) + "-wal").exists())
        with closing(sqlite3.connect(self.dest.as_uri() + "?mode=ro", uri=True)) as db:
            for table in ("events", "delivery", "decision", "projector_state"):
                sql = f"SELECT * FROM {table} ORDER BY rowid"
                rows = store.execute_strict(sql)
                self.assertTrue(rows, table)
                self.assertEqual(db.execute(sql).fetchall(), rows)
            self.assertEqual(db.execute("SELECT project FROM events ORDER BY id").fetchall(),
                             [("alpha",), ("beta",)])
            self.assertEqual(db.execute("SELECT choice FROM decision").fetchall(), [("CSV",)])

    def test_refuses_overwrite_or_orphaned_sidecars(self):
        store = Store(str(self.source))
        store.close()
        for suffix in ("", "-wal", "-journal", "-shm"):
            target = Path(str(self.dest) + suffix)
            target.write_bytes(b"keep")
            result = self.backup()
            self.assertEqual(result.returncode, 1)
            self.assertEqual(target.read_bytes(), b"keep")
            target.unlink()
            self.assertFalse(self.dest.exists())

    def test_missing_and_unrelated_sources_are_not_initialized(self):
        missing = self.root / "missing" / "example.db"
        result = self.backup("--db", str(missing))
        self.assertEqual(result.returncode, 1)
        self.assertFalse(missing.parent.exists())
        self.assertFalse(self.dest.exists())
        with closing(sqlite3.connect(self.source)) as db:
            db.execute("CREATE TABLE unrelated (id INTEGER)")
        before = self.source.read_bytes()
        result = self.backup()
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(self.source.read_bytes(), before)
        self.assertFalse(self.dest.exists())

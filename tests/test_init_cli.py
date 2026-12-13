"""Store initialization must not tell a setup script to proceed on failure."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


class InitCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.default = self.root / "unused.db"

    def init(self, path):
        result = subprocess.run(
            [sys.executable, "-m", "prebrief.cli", "init", "--db", str(path)],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PREBRIEF_DB": str(self.default), "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertFalse(self.default.exists())
        self.assertNotIn("Traceback", result.stderr)
        return result

    def test_setup_rejects_unusable_paths_and_non_databases(self):
        bad = self.root / "bad.db"
        bad.write_bytes(b"not a database")
        for path in (bad, bad / "child.db", self.root, ""):
            with self.subTest(path=path):
                result = self.init(path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertIn("prebrief init:", result.stderr)
        self.assertEqual(bad.read_bytes(), b"not a database")

    def test_new_and_existing_store_must_have_the_required_columns(self):
        db = self.root / "nested" / "example.db"
        for _ in range(2):
            result = self.init(db)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(f"store ready: {db}", result.stdout)
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("ALTER TABLE plan_node RENAME COLUMN title TO missing_title")
        result = self.init(db)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, "")
        self.assertIn("plan_node.title", result.stderr)
        self.assertIn("prebrief doctor", result.stderr)

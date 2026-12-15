"""The package entry point works from a checkout without a console script."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class ModuleCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "scratch store.db"

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "prebrief", *args],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PREBRIEF_DB": str(self.db), "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", timeout=10,
        )

    def test_help_needs_no_store(self):
        result = self.run_cli("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage: prebrief", result.stdout)
        self.assertFalse(self.db.exists())

    def test_command_exit_status_and_json(self):
        missing = self.run_cli("stats")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("prebrief stats:", missing.stderr)
        self.assertEqual(missing.stdout, "")
        self.assertFalse(self.db.exists())
        init = self.run_cli("init", "--db", str(self.db))
        self.assertEqual(init.returncode, 0, init.stderr)
        result = self.run_cli("stats", "--db", str(self.db))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["last_24h"]["deliveries"], 0)

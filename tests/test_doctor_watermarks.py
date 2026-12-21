"""Keep Prebrief's restore diagnostic aligned with strict payload preview."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class DoctorWatermarks(unittest.TestCase):
    def test_snapshot_lookup_detects_unusable_delivery_watermarks_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            source = home / "fictional.db"
            backup = home / "portable.db"
            env = {**os.environ, "HOME": tmp, "USERPROFILE": tmp, "PYTHONIOENCODING": "utf-8"}

            def run(*args, database=backup):
                return subprocess.run(
                    [sys.executable, "-m", "prebrief", *args, "--db", str(database)],
                    cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=10,
                )

            setup = run("init", database=source)
            self.assertEqual(setup.returncode, 0, setup.stderr)
            with closing(sqlite3.connect(source)) as db:
                db.executemany(
                    "INSERT INTO delivery(agent_id,item_ref,watermark) VALUES (?,?,?)",
                    [("fixture-bad-reader", "manual", 0),
                     ("fixture-bad-reader", "wm", "fictional-unusable"),
                     ("fixture-other", "attention:v2:synthetic:ordinal", 1.5),
                     ("fixture-other", "wm", -1),
                     ("fixture-legacy", "manual", None),
                     ("fixture-legacy", "wm", None),
                     ("fixture-legacy", "attention:v2:synthetic:ordinal", 4)],
                )
                db.commit()
            snap = run("backup", str(backup), database=source)
            self.assertEqual(snap.returncode, 0, snap.stderr)
            before = backup.read_bytes()

            broken = run("payload", "fixture-bad-reader", "fictional-session", "--preview")
            self.assertEqual(broken.returncode, 1, broken.stderr)
            self.assertEqual(broken.stdout, "")
            healthy = run("payload", "fixture-legacy", "fictional-session", "--preview")
            self.assertEqual(healthy.returncode, 0, healthy.stderr)

            diagnosed = run("doctor", "--json")
            self.assertEqual(diagnosed.returncode, 1, diagnosed.stdout)
            report = json.loads(diagnosed.stdout)
            self.assertEqual(report["status"], "error")
            watermark, = [c for c in report["checks"] if c["check"] == "ledger.watermarks"]
            self.assertEqual(watermark["status"], "error")
            self.assertIn("3 invalid", watermark["detail"])
            self.assertIn("7", watermark["detail"])
            readable = run("doctor")
            self.assertEqual(readable.returncode, 1, readable.stdout)
            self.assertIn("ledger.watermarks", readable.stdout)
            self.assertIn("3 invalid", readable.stdout)
            for secret in ("fixture-bad-reader", "fixture-other", "fictional-unusable"):
                self.assertNotIn(secret, diagnosed.stdout)
                self.assertNotIn(secret, readable.stdout)
            self.assertEqual(backup.read_bytes(), before)
            self.assertFalse(any(Path(str(backup) + ext).exists() for ext in ("-wal", "-shm", "-journal")))

            # Verify a known-good snapshot with valid integer or legacy NULL rows.
            with closing(sqlite3.connect(backup)) as db:
                db.execute("DELETE FROM delivery WHERE agent_id != 'fixture-legacy'")
                db.commit()
            repaired = run("doctor", "--json")
            self.assertEqual(repaired.returncode, 0, repaired.stdout)
            checks = json.loads(repaired.stdout)["checks"]
            self.assertEqual(next(c["status"] for c in checks if c["check"] == "ledger.watermarks"), "ok")

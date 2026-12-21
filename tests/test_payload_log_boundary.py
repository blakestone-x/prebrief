"""An older backup must not claim a newer recipient checkpoint is unchanged."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from prebrief import Store


ROOT = Path(__file__).resolve().parents[1]


class PayloadLogBoundary(unittest.TestCase):
    def test_forward_checkpoint_refuses_output_from_shorter_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "fictional.db"
            snapshot = root / "portable.db"
            with closing(Store(str(source))) as store:
                store.event("observation", "fixture", "s", {"note": "fictional task"}, project="workshop")
                store.event("observation", "peer", "s", {"note": "separate task"}, project="other")
                store.execute_strict(
                    "INSERT INTO delivery(agent_id,item_ref,watermark) VALUES(?,?,?)",
                    ("future-fixture", "manual", 0))
                store.execute_strict(
                    "INSERT INTO delivery(agent_id,item_ref,watermark) VALUES(?,?,?)",
                    ("future-fixture", "wm", 5))
                for ref, watermark in (("manual", None), ("wm", 2),
                                       ("attention:v2:fixture:ordinal", 99)):
                    store.execute_strict(
                        "INSERT INTO delivery(agent_id,item_ref,watermark) VALUES(?,?,?)",
                        ("legacy-fixture", ref, watermark))

            def run(*args, db=snapshot):
                return subprocess.run(
                    [sys.executable, "-m", "prebrief", *args, "--db", str(db)],
                    cwd=ROOT, env={**os.environ, "HOME": tmp, "USERPROFILE": tmp,
                                   "PYTHONIOENCODING": "utf-8"},
                    capture_output=True, encoding="utf-8", timeout=10,
                )

            backup = run("backup", str(snapshot), db=source)
            self.assertEqual(backup.returncode, 0, backup.stderr)
            before = snapshot.read_bytes()
            for flags in (("--preview",), ()):
                blocked = run("payload", "future-fixture", "s", "--project", "workshop", *flags)
                self.assertEqual(blocked.returncode, 1, blocked)
                self.assertEqual(blocked.stdout, "")
                self.assertIn("ahead of this store's event log", blocked.stderr)
                self.assertNotIn("future-fixture", blocked.stderr)
                if flags:
                    self.assertEqual(snapshot.read_bytes(), before)
            diagnosis = run("doctor", "--json")
            self.assertEqual(diagnosis.returncode, 1, diagnosis.stdout)
            checks = {row["check"]: row for row in json.loads(diagnosis.stdout)["checks"]}
            self.assertEqual(checks["ledger.watermarks"]["status"], "ok")
            head = checks["ledger.event_head"]
            self.assertEqual(head["status"], "error")
            self.assertIn("1 recipient event cursors", head["detail"])
            self.assertNotIn("future-fixture", diagnosis.stdout)
            # Don't compare against the project's own tail (event 1), or
            # interpret an attention ordinal as advancing the event log.
            compatible = run("payload", "legacy-fixture", "s", "--project", "workshop", "--preview")
            self.assertEqual(compatible.returncode, 0, compatible)
            self.assertIn("fleet unchanged", compatible.stdout)
            first = run("payload", "new-fixture", "s", "--project", "workshop", "--preview")
            self.assertEqual(first.returncode, 0, first)
            self.assertIn("FLEET BRIEF", first.stdout)
            with closing(sqlite3.connect(snapshot)) as db:
                self.assertEqual(db.execute("SELECT watermark FROM delivery WHERE agent_id=? AND item_ref='wm'",
                                            ("future-fixture",)).fetchone(), (5,))

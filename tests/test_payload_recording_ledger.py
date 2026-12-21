"""Explicit delivery must not guess at unreadable or damaged recipient state."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from prebrief import Store


ROOT = Path(__file__).resolve().parents[1]


class PayloadRecordingLedger(unittest.TestCase):
    def test_bad_recipient_state_refuses_both_modes_without_advancing_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "fictional.db"
            rows = [
                ("negative-fixture", "manual", 0),
                ("negative-fixture", "wm", -1),
                ("fraction-fixture", "manual", 0),
                ("fraction-fixture", "wm", 0),
                ("fraction-fixture", "attention:v2:fixture:ordinal", 1.5),
                ("text-fixture", "manual", 0),
                ("text-fixture", "wm", "fictional-unreadable"),
                ("legacy-fixture", "manual", None),
                ("legacy-fixture", "wm", None),
            ]
            with closing(Store(str(target))) as store:
                store.event("observation", "fixture", "one", {"note": "Synthetic sticky note"},
                            project="workshop")
                for row in rows:
                    store.execute_strict("INSERT INTO delivery(agent_id,item_ref,watermark) "
                                         "VALUES (?,?,?)", row)

            def run(agent, *flags):
                return subprocess.run(
                    [sys.executable, "-m", "prebrief", "payload", agent, "one",
                     "--project", "workshop", "--db", str(target), *flags],
                    cwd=ROOT, env={**os.environ, "HOME": tmp, "USERPROFILE": tmp,
                                   "PYTHONIOENCODING": "utf-8"},
                    capture_output=True, encoding="utf-8", timeout=10,
                )

            def ledger():
                with closing(sqlite3.connect(target)) as db:
                    return db.execute("SELECT * FROM delivery ORDER BY agent_id, item_ref").fetchall()

            before_ledger = ledger()
            before_preview = target.read_bytes()
            for recipient in ("negative-fixture", "fraction-fixture", "text-fixture"):
                blocked = run(recipient, "--preview")
                self.assertEqual(blocked.returncode, 1, blocked)
                self.assertEqual(blocked.stdout, "")
            self.assertEqual(target.read_bytes(), before_preview)

            for recipient in ("negative-fixture", "fraction-fixture", "text-fixture"):
                blocked = run(recipient)
                self.assertEqual(blocked.returncode, 1, blocked)
                self.assertEqual(blocked.stdout, "")
                self.assertIn("could not read the recipient delivery ledger", blocked.stderr)
                self.assertNotIn(recipient, blocked.stderr)
                self.assertNotIn("fictional-unreadable", blocked.stderr)
                self.assertEqual(ledger(), before_ledger)

            # Legacy NULL is an allowed cursor. Malformed unrelated recipients
            # must neither block its update nor get silently repaired by it.
            legacy = run("legacy-fixture")
            self.assertEqual(legacy.returncode, 0, legacy.stderr)
            self.assertIn("Synthetic sticky note", legacy.stdout)
            self.assertIn("fleet unchanged", run("legacy-fixture").stdout)
            self.assertEqual([row for row in ledger() if row[0] != "legacy-fixture"],
                             [row for row in before_ledger if row[0] != "legacy-fixture"])

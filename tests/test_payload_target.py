"""The explicit payload command must not initialize the wrong handoff store."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class PayloadTargetTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        self.home = Path(home.name)
        self.fallback = self.home / "default.db"
        self.env = {**os.environ, "HOME": home.name, "USERPROFILE": home.name,
                    "PREBRIEF_DB": str(self.fallback), "PYTHONIOENCODING": "utf-8"}

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-m", "prebrief", *args],
                              cwd=ROOT, env=self.env, capture_output=True,
                              encoding="utf-8", timeout=10)

    def payload(self, source=None):
        args = ("payload", "workshop:reviewer:1", "handoff", "--project", "workshop")
        if source is not None:
            args += ("--db", str(source))
        return self.run_cli(*args)

    def test_refuses_to_adopt_an_unrelated_database(self):
        target = self.home / "recipes.db"
        with closing(sqlite3.connect(target)) as db:
            db.execute("CREATE TABLE recipes (title TEXT)")
            db.execute("INSERT INTO recipes VALUES ('fictional scones')")
            db.commit()
        before = target.read_bytes()
        result = self.payload(target)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "")
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(list(self.home.iterdir()), [target])

    def test_partial_events_schema_is_rejected_before_migration(self):
        target = self.home / "partial.db"
        with closing(sqlite3.connect(target)) as db:
            db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY, hash TEXT, ts REAL, "
                       "kind TEXT, actor TEXT, session TEXT)")
        before = target.read_bytes()
        result = self.payload(target)
        self.assertEqual(result.returncode, 1, result)
        self.assertEqual(result.stdout, "")
        self.assertIn("recording requires an existing Prebrief event store", result.stderr)
        self.assertEqual(target.read_bytes(), before)
        self.assertEqual(list(self.home.iterdir()), [target])

    def test_bad_target_is_not_a_success_and_emits_no_payload(self):
        missing = self.home / "typo" / "target.db"
        obstruction = self.home / "not-a-directory"
        obstruction.write_text("fixture", encoding="utf-8")
        damaged = self.home / "truncated.db"
        damaged.write_bytes(b"interrupted snapshot copy")
        for target in (missing, obstruction / "child.db", damaged, None):
            with self.subTest(target=target):
                result = self.payload(target)
                self.assertEqual(result.returncode, 1, result)
                self.assertEqual(result.stdout, "")
                self.assertNotIn("Traceback", result.stderr)
        self.assertFalse(missing.parent.exists())
        self.assertFalse(self.fallback.exists())
        self.assertEqual(obstruction.read_text(encoding="utf-8"), "fixture")
        self.assertEqual(damaged.read_bytes(), b"interrupted snapshot copy")

    def test_explicit_init_then_recording_and_quiet_repeat(self):
        target = self.home / "working.db"
        init = self.run_cli("init", "--db", str(target))
        self.assertEqual(init.returncode, 0, init.stderr)
        result = self.payload(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("FLEET BRIEF", result.stdout)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute("SELECT item_ref FROM delivery ORDER BY item_ref").fetchall(),
                             [("manual",), ("wm",)])
        repeat = self.payload(target)
        self.assertEqual(repeat.returncode, 0, repeat.stderr)
        self.assertIn("fleet unchanged", repeat.stdout)
        self.assertFalse(self.fallback.exists())

    def test_compatible_old_event_log_can_be_recorded_without_discarding_existing_rows(self):
        target = self.home / "legacy.db"
        with closing(sqlite3.connect(target)) as db:
            db.executescript("""
                CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT,
                    hash TEXT UNIQUE, ts REAL, kind TEXT, actor TEXT, session TEXT,
                    payload TEXT);
                INSERT INTO events (id, hash, ts, kind, actor, session, payload)
                VALUES (1, 'fixture', 1, 'observation', 'fixture', 'offline', '{}');
                CREATE TABLE labels (label TEXT);
                INSERT INTO labels VALUES ('fictional shelf');
            """)
        result = self.payload(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("FLEET BRIEF", result.stdout)
        with closing(sqlite3.connect(target)) as db:
            self.assertEqual(db.execute("SELECT id, hash, payload, project FROM events").fetchall(),
                             [(1, "fixture", "{}", "default")])
            self.assertEqual(db.execute("SELECT label FROM labels").fetchall(),
                             [("fictional shelf",)])
            self.assertEqual(db.execute("SELECT item_ref FROM delivery ORDER BY item_ref").fetchall(),
                             [("manual",), ("wm",)])

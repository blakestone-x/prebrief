"""Doctor must detect missing uniqueness even when the columns survived."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from prebrief import Store
from prebrief.inject import mark_used


class DoctorKeys(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "fleet.db"
        Store(str(self.db)).close()

    def doctor(self):
        before = self.db.read_bytes()
        result = subprocess.run(
            [sys.executable, "-m", "prebrief.cli", "doctor", "--json", "--db", str(self.db)],
            cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(result.stderr, "")
        return result.returncode, {c["check"]: c for c in json.loads(result.stdout)["checks"]}

    def test_attention_deliveries_do_not_dilute_doctor_activity_matches(self):
        with closing(Store(str(self.db))) as store:
            store.execute_strict("INSERT INTO decision(subject) VALUES('glaze')")
            did = store.execute_strict("SELECT id FROM decision")[0][0]
            store.execute_strict(
                "INSERT INTO delivery(agent_id,item_ref) VALUES('agent',?)", (f"decision:{did}",))
            self.assertEqual(mark_used(store, "agent", "notes/glaze.txt"), 1)
            for ref in ["manual", "wm", *(f"attention:{n:016x}" for n in range(8))]:
                store.execute_strict("INSERT INTO delivery(agent_id,item_ref) VALUES('agent',?)", (ref,))

        code, checks = self.doctor()
        self.assertEqual(code, 0)
        check = checks["delivery.effectiveness"]
        self.assertEqual(check["status"], "ok")
        self.assertIn("1/1 eligible items matched activity (100%)", check["detail"])
        self.assertIn("8 other delivered items excluded", check["detail"])

        with closing(Store(str(self.db))) as store:
            store.execute_strict("UPDATE delivery SET used_at=NULL WHERE item_ref LIKE 'decision:%'")
        _, checks = self.doctor()
        check = checks["delivery.effectiveness"]
        self.assertEqual(check["status"], "warn")
        self.assertIn("0/1 eligible items matched activity (0%)", check["detail"])

        with closing(Store(str(self.db))) as store:
            store.execute_strict("DELETE FROM delivery WHERE item_ref LIKE 'decision:%'")
        _, checks = self.doctor()
        check = checks["delivery.effectiveness"]
        self.assertEqual(check["status"], "ok")
        self.assertIn("no eligible deliveries", check["detail"])

    def test_rebuilt_tables_with_all_columns_but_no_keys_are_not_healthy(self):
        with closing(sqlite3.connect(self.db)) as conn:
            for table in ("events", "awareness", "delivery"):
                conn.execute(f"ALTER TABLE {table} RENAME TO old_{table}")
                conn.execute(f"CREATE TABLE {table} AS SELECT * FROM old_{table}")
                conn.execute(f"DROP TABLE old_{table}")
            # Neither a partial index nor a wider unique key enforces these keys.
            conn.execute("CREATE UNIQUE INDEX partial_hash ON events(hash) WHERE kind='test'")
            conn.execute("CREATE UNIQUE INDEX wider_delivery ON delivery(agent_id, item_ref, state)")
            conn.execute("CREATE INDEX plain_agent ON awareness(agent_id)")
        code, checks = self.doctor()
        self.assertEqual(checks["schema.live_columns"]["status"], "ok")
        self.assertEqual(code, 1)
        check = checks["schema.unique_keys"]
        self.assertEqual(check["status"], "error")
        for key in ("events(hash)", "awareness(agent_id)", "delivery(agent_id, item_ref)"):
            self.assertIn(key, check["detail"])

    def test_accepts_declared_keys_and_equivalent_indexes(self):
        code, checks = self.doctor()
        self.assertEqual(code, 0)
        self.assertEqual(checks["schema.unique_keys"]["status"], "ok")
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("ALTER TABLE delivery RENAME TO old_delivery")
            conn.execute("CREATE TABLE delivery AS SELECT * FROM old_delivery")
            conn.execute("DROP TABLE old_delivery")
            conn.execute("CREATE UNIQUE INDEX ordered_ref ON delivery(item_ref, agent_id)")
        code, checks = self.doctor()
        self.assertEqual(code, 0)
        self.assertEqual(checks["schema.unique_keys"]["status"], "ok")

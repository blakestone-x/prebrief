"""Daily assessment counts recorded traversals, not mentions of them."""
import tempfile
import unittest
from pathlib import Path

from prebrief import Store
from prebrief.cli import _assess_stats
from prebrief.client import traverse


class AssessmentTraversals(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "day.db"))
        self.addCleanup(self.store.close)

    def test_only_explicit_traversals_in_window_count(self):
        traverse(self.store, "a", "where?", [])
        for payload in ({"improve": "review traversal", "q": "noise"},
                        {"traversal": False}, {"traversal": "false"},
                        {"nested": {"traversal": True}}):
            self.store.event("observation", "other", "notes", payload)
        traverse(self.store, "old", "yesterday?", [])
        self.store.sql("UPDATE events SET ts=0 WHERE actor='old'")
        stats = _assess_stats(self.store)
        self.assertEqual(stats["traversals"], [(1,)])
        self.assertEqual(stats["top_asked"], [("where?", 1)])

    def test_corrupt_legacy_row_does_not_erase_rankings(self):
        traverse(self.store, "bad", "lost", [])
        self.store.sql("UPDATE events SET payload=? WHERE actor='bad'",
                       ('{"traversal":true,"q":',))
        traverse(self.store, "a", " where? ", [])
        traverse(self.store, "b", "where?", [])
        traverse(self.store, "c", "", [])
        stats = _assess_stats(self.store)
        self.assertEqual(stats["top_asked"], [("where?", 2)])
        self.assertEqual(stats["traversals"], [(3,)])


class AssessmentVerdict(unittest.TestCase):
    def assess(self, verdict):
        import io
        import json
        from unittest.mock import patch
        from prebrief.cli import _assess_local

        response = json.dumps({"message": {"content": json.dumps(verdict)}})
        with patch("urllib.request.urlopen", return_value=io.BytesIO(response.encode())):
            return _assess_local({})

    def test_bad_verdict_fields_use_stats_fallback(self):
        for field, value in (("caught", [None]), ("fixed_or_fine", None),
                             ("fixed_or_fine", "bad"), ("improve", {}),
                             ("improve", " "), ("confidence", True),
                             ("confidence", 1.1), ("confidence", -1),
                             ("confidence", float("nan")), ("confidence", "0.5")):
            with self.subTest(field=field, value=value):
                out, model = self.assess({"caught": [], field: value})
                self.assertEqual(model, "fallback")
                self.assertEqual(out["confidence"], 0.0)

    def test_valid_verdict_and_missing_optional_fields(self):
        for score in (0, 0.5, 1):
            verdict = {"caught": ["issue"], "fixed_or_fine": ["ok"],
                       "improve": "show count", "confidence": score}
            self.assertEqual(self.assess(verdict), (verdict, "qwen3:14b"))
        out, model = self.assess({"caught": []})
        self.assertEqual(model, "qwen3:14b")
        self.assertEqual(out["fixed_or_fine"], [])
        self.assertEqual(out["improve"], "no change proposed")
        self.assertEqual(out["confidence"], 0.0)


class OfflineReport(unittest.TestCase):
    def test_explicit_offline_writes_report_and_observation_without_a_model(self):
        import contextlib
        import io
        import json
        import os
        from unittest.mock import patch
        from prebrief import cli

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "day.db"
            store = Store(str(db))
            try:
                traverse(store, "a", "Where is the demo?", [])
                with patch.dict(os.environ, HOME=tmp, USERPROFILE=tmp, PREBRIEF_DB=str(db)), \
                        patch.object(Store, "close", autospec=True, side_effect=Store.close) as close, \
                        patch.object(cli, "_assess_local") as model, \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(cli.main(["assess", "--offline"]), 0)
                close.assert_called_once()
                model.assert_not_called()
                report, = (Path(tmp) / ".prebrief" / "reports").glob("mt-assess-*.md")
                text = report.read_text(encoding="utf-8")
                self.assertIn("no model verdict", text)
                self.assertIn("Where is the demo?", text)
                self.assertNotIn("unavailable", text)
                row, = store.execute_strict(
                    "SELECT payload FROM events WHERE actor='mt-assess' AND kind='observation'")
                observation = json.loads(row[0])
                self.assertEqual(observation["assessor"], "offline")
                self.assertEqual(observation["caught"], [])
            finally:
                store.close()

    def test_assessment_closes_store_when_stats_fail(self):
        from argparse import Namespace
        from unittest.mock import patch
        from prebrief import cli

        with patch("prebrief.store.Store") as factory, \
                patch.object(cli, "_assess_stats", side_effect=RuntimeError("stats failed")):
            with self.assertRaisesRegex(RuntimeError, "stats failed"):
                cli.cmd_assess(Namespace(offline=True))
            factory.assert_called_once_with(require_event_log=True)
            factory.return_value.close.assert_called_once_with()


class AssessmentFailures(unittest.TestCase):
    def setUp(self):
        import os
        from unittest.mock import patch

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "day.db"
        env = patch.dict(os.environ, HOME=tmp.name, USERPROFILE=tmp.name,
                         PREBRIEF_DB=str(self.db))
        env.start()
        self.addCleanup(env.stop)
        self.reports = Path(tmp.name) / ".prebrief" / "reports"
        self.reports.mkdir(parents=True)

    def run_failed(self, *flags):
        import contextlib
        import io
        from unittest.mock import patch
        from prebrief import cli

        out, err = io.StringIO(), io.StringIO()
        with patch.object(cli, "_assess_local") as model, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = cli.main(["assess", *flags])
        model.assert_not_called()
        self.assertEqual(result, 1)
        self.assertIn("prebrief assess:", err.getvalue())
        return out.getvalue(), err.getvalue()

    def test_unreadable_stats_preserve_prior_report(self):
        import time

        report = self.reports / time.strftime("mt-assess-%Y-%m-%d.md")
        report.write_bytes(b"yesterday's successful run")
        self.db.write_bytes(b"not a SQLite file")
        for flags in (["--offline"], []):
            with self.subTest(flags=flags):
                out, _ = self.run_failed(*flags)
                self.assertNotIn("report ->", out)
                self.assertEqual(report.read_bytes(), b"yesterday's successful run")

    def test_observation_failure_identifies_saved_report(self):
        store = Store(str(self.db))
        try:
            store.execute_strict("""
                CREATE TRIGGER refuse BEFORE INSERT ON events
                BEGIN SELECT RAISE(ABORT, 'fixture'); END
            """)
        finally:
            store.close()
        out, err = self.run_failed("--offline")
        report, = self.reports.glob("mt-assess-*.md")
        self.assertIn(str(report), out)
        self.assertIn("observation", err)

    def test_report_encoding_failure_does_not_truncate_previous_report(self):
        import time
        from unittest.mock import patch
        from prebrief import cli

        report = self.reports / time.strftime("mt-assess-%Y-%m-%d.md")
        report.write_bytes(b"previous")
        Store(str(self.db)).close()
        verdict = {"caught": [], "fixed_or_fine": [], "improve": "\ud800",
                   "confidence": 1.0}
        with patch.object(cli, "_assess_local", return_value=(verdict, "mock")):
            import contextlib
            import io
            with contextlib.redirect_stderr(io.StringIO()):
                result = cli.main(["assess"])
        self.assertEqual(report.read_bytes(), b"previous")
        self.assertEqual(list(self.reports.iterdir()), [report])
        self.assertEqual(result, 1)


class AssessmentCLIPath(unittest.TestCase):
    def test_offline_assess_cannot_bootstrap_missing_or_unrelated_store(self):
        import os
        import sqlite3
        import subprocess
        import sys
        import time
        from contextlib import closing

        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            reports = home / ".prebrief" / "reports"
            reports.mkdir(parents=True)
            report = reports / time.strftime("mt-assess-%Y-%m-%d.md")
            prior = b"previous successful synthetic report\n"
            report.write_bytes(prior)
            missing = home / "misspelled" / "source.db"
            unrelated = home / "other.db"
            with closing(sqlite3.connect(unrelated)) as db:
                db.execute("CREATE TABLE fixture (name TEXT)")
            original_db = unrelated.read_bytes()

            for target in (missing, unrelated):
                with self.subTest(target=target.name):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "assess", "--offline"],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "HOME": tmp, "USERPROFILE": tmp, "PREBRIEF_DB": str(target)},
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("prebrief assess:", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(report.read_bytes(), prior)
                    self.assertEqual(list(reports.iterdir()), [report])
            self.assertFalse(missing.parent.exists())
            self.assertEqual(unrelated.read_bytes(), original_db)
            with closing(sqlite3.connect(unrelated)) as db:
                self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [("fixture",)])

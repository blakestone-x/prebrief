"""Check actual scoped decision JSON and projection boundaries through the CLI."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from prebrief import Store, make_decision, open_plan, project_events, set_plan_status, supersede_decision

ROOT = Path(__file__).resolve().parents[1]


def cli(*args):
    return subprocess.run(
        [sys.executable, "-B", "-S", "-m", "prebrief", *map(str, args)],
        cwd=ROOT, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        capture_output=True, encoding="utf-8", timeout=10, check=False,
    )


def evidence(db, project, ident, *args):
    return cli("decision-evidence", ident, "--db", db, "--project", project, *args)


def decision(store, project, choice, **kwargs):
    return make_decision(
        store, "fixture-author", "fixture-session", "private-subject", choice,
        rationale="private-rationale", binds="private-binds", project=project, **kwargs,
    )


class DecisionEvidenceTests(unittest.TestCase):
    def test_scoped_read_only_snapshot_and_explicit_exact_choice(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fictional.db"
            with closing(Store(str(db))) as store:
                goal = open_plan(store, "fixture-author", "fixture-session", "Museum card proof", project="museum")
                choice = 'Fictional grey proof: ' + 'É' * 120 + '\x00after-nul'
                ident = decision(store, "museum", choice, scope_root=goal)
                hidden = decision(store, "workshop", "other-project", decision_id=100)
                self.assertTrue(goal and ident and hidden)
                self.assertEqual(project_events(store)["errors"], 0)
                before = store.execute_strict("SELECT * FROM delivery")
                preview = cli("payload", "first-reviewer", "new-session", "--preview",
                              "--project", "museum", "--task", "Museum card proof", "--db", db)
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertIn(f"[decision:{ident}]", preview.stdout)
                self.assertNotIn("other-project", preview.stdout)
                self.assertNotIn("after-nul", preview.stdout)

                read = evidence(db, "museum", ident)
                self.assertEqual((read.returncode, read.stderr), (0, ""))
                result = json.loads(read.stdout)
                self.assertEqual(result, {
                    "schema": "prebrief-decision-evidence/v1",
                    "project": "museum",
                    "decision_id": ident,
                    "decision_project": "museum",
                    "status": "standing",
                    "projection": "caught_up_in_snapshot",
                    "scope": {"kind": "build", "visibility": "visible", "id": goal, "status": "open"},
                })
                detailed = evidence(db, "museum", ident, "--include-choice")
                self.assertEqual((detailed.returncode, detailed.stderr), (0, ""))
                self.assertEqual(json.loads(detailed.stdout), {**result, "choice": choice})
                for private_text in ("private-subject", "private-rationale", "private-binds",
                                     "after-nul", "Museum card proof"):
                    self.assertNotIn(private_text, read.stdout)
                for private_text in ("private-subject", "private-rationale", "private-binds", "Museum card proof"):
                    self.assertNotIn(private_text, detailed.stdout)
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), before)
                # A completed build does not retire its standing decisions.
                self.assertTrue(set_plan_status(
                    store, "fixture-author", "fixture-session", goal, "done", project="museum"))
                self.assertEqual(project_events(store)["errors"], 0)
                self.assertEqual(json.loads(evidence(db, "museum", ident).stdout)["scope"]["status"], "done")

    def test_reject_choice_cutoff_distinguishes_short_from_ambiguous_projection(self):
        # Both the exact 500-character choice and the clipped 501-character one end in 5.
        prefix = "private-choice:" + "é" * 483 + ":"
        self.assertEqual(len(prefix), 499)
        guard = "--reject-choice-cutoff"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fictional.db"
            with closing(Store(str(db))) as store:
                ids = [decision(store, "museum", prefix + suffix) for suffix in ("", "5", "50")]
                self.assertTrue(all(ids))
                self.assertEqual(project_events(store)["errors"], 0)
            for ident, suffix in zip(ids, ("", "5", "5")):
                plain = evidence(db, "museum", ident, "--include-choice")
                self.assertEqual((plain.returncode, plain.stderr), (0, ""))
                report = json.loads(plain.stdout)
                self.assertEqual(report["schema"], "prebrief-decision-evidence/v1")
                self.assertEqual(report["choice"], prefix + suffix)
                guarded = evidence(db, "museum", ident, "--include-choice", guard)
                if not suffix:
                    self.assertEqual((guarded.returncode, guarded.stderr), (0, ""))
                    self.assertEqual(json.loads(guarded.stdout), report)
                else:
                    self.assertEqual((guarded.returncode, guarded.stdout), (1, ""))
                    self.assertNotIn("private-", guarded.stderr)
            missing = evidence(db, "museum", ids[0], guard)
            self.assertEqual((missing.returncode, missing.stdout), (1, ""))
            self.assertIn("--include-choice", missing.stderr)

    def test_protected_rows_and_pending_projections_do_not_print_a_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fixture.db"
            with closing(Store(str(db))) as store:
                goal = open_plan(store, "fixture-author", "fixture-session", "Hidden title", project="workshop")
                shared = decision(store, "workshop", "fixture shared choice", scope_root=goal, shared=1)
                own = decision(store, "museum", "private local choice")
                self.assertTrue(goal and shared and own)
                self.assertEqual(project_events(store)["errors"], 0)
                report = json.loads(evidence(db, "museum", shared).stdout)
                self.assertEqual(report["decision_project"], "workshop")
                self.assertEqual(report["scope"], {"kind": "build", "visibility": "unavailable"})
                wrong = evidence(db, "workshop", own, "--include-choice")
                absent = evidence(db, "workshop", 999, "--include-choice")
                self.assertEqual((wrong.returncode, wrong.stdout, wrong.stderr),
                                 (absent.returncode, absent.stdout, absent.stderr))
                self.assertEqual((wrong.returncode, wrong.stdout), (1, ""))
                self.assertNotIn("private local choice", wrong.stderr)

                self.assertTrue(supersede_decision(
                    store, "fixture-author", "fixture-session", shared, "changed fixture", project="workshop"))
                pending = evidence(db, "museum", shared, "--include-choice")
                self.assertEqual((pending.returncode, pending.stdout), (1, ""))
                self.assertIn("pending events", pending.stderr)
                self.assertNotIn("workshop", pending.stderr)
                self.assertEqual(project_events(store)["errors"], 0)
                retired = evidence(db, "museum", shared, "--include-choice")
                missing = evidence(db, "museum", 999, "--include-choice")
                self.assertEqual((retired.returncode, retired.stdout, retired.stderr),
                                 (missing.returncode, missing.stdout, missing.stderr))
                self.assertEqual((retired.returncode, retired.stdout), (1, ""))

    def test_bad_storage_and_args_do_not_create_store_or_disclose_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "private-marker" / "missing.db"
            response = evidence(missing, "museum", 1)
            self.assertEqual((response.returncode, response.stdout), (1, ""))
            self.assertNotIn("private-marker", response.stderr)
            self.assertFalse(missing.parent.exists())
            legacy = Path(tmp) / "incomplete.db"
            with closing(sqlite3.connect(legacy)) as conn:
                conn.execute("CREATE TABLE decision (id INTEGER PRIMARY KEY)")
            before = legacy.read_bytes()
            bad = evidence(legacy, "museum", 1)
            self.assertEqual((bad.returncode, bad.stdout), (1, ""))
            self.assertEqual(legacy.read_bytes(), before)
            for project, ident in (("", 1), ("museum", "1.0"), ("museum", "9223372036854775808"),
                                   ("x" * 65, 1)):
                with self.subTest(ident=ident, project=project):
                    invalid = evidence(missing, project, ident)
                    self.assertNotEqual(invalid.returncode, 0)
                    self.assertEqual(invalid.stdout, "")
                    self.assertFalse(missing.parent.exists())


if __name__ == "__main__":
    unittest.main()

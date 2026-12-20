"""Preview a recipient's next payload without consuming any delivery."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from prebrief import Store, compose, make_decision, open_plan, project_events, set_plan_status


class PayloadPreview(unittest.TestCase):
    def test_cli_preview_rejects_missing_and_incomplete_stores_without_setup(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "typo" / "scratch.db"
            legacy = Path(tmp) / "legacy.db"
            conn = sqlite3.connect(legacy)
            conn.execute("CREATE TABLE decision (id INTEGER PRIMARY KEY)")
            conn.close()
            before = legacy.read_bytes()
            fallback = Path(tmp) / "unused.db"
            for path in (str(missing), str(legacy), ""):
                with self.subTest(path=path):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief.cli", "payload", "reviewer", "session",
                         "--preview", "--db", path],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PREBRIEF_DB": str(fallback)},
                        capture_output=True, text=True, timeout=10,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("prebrief payload:", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
            self.assertFalse(missing.parent.exists())
            self.assertEqual(legacy.read_bytes(), before)
            self.assertFalse(fallback.exists())

    def test_cli_preview_fails_on_invalid_recipient_watermark_without_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def preview(agent):
                    return subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", agent, "session",
                         "--db", str(db), "--project", "example", "--preview"],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )

                compose(store, "reviewer", "session", project="example")
                before = preview("reviewer")
                self.assertEqual(before.returncode, 0, before.stderr)
                self.assertIn("fleet unchanged", before.stdout)
                for damaged in ("not-a-watermark", 1.5, -1):
                    with self.subTest(damaged=damaged):
                        store.execute_strict(
                            "UPDATE delivery SET watermark=? WHERE agent_id=? AND item_ref='wm'",
                            (damaged, "reviewer"))
                        ledger = store.execute_strict("SELECT * FROM delivery")
                        bad = preview("reviewer")
                        self.assertEqual(bad.returncode, 1, bad)
                        self.assertEqual(bad.stdout, "")
                        self.assertIn("could not read the recipient delivery ledger", bad.stderr)
                        self.assertNotIn("Traceback", bad.stderr)
                        self.assertNotIn(str(damaged), bad.stderr)
                        other = preview("new-reader")
                        self.assertEqual(other.returncode, 0, other.stderr)
                        self.assertIn("FLEET BRIEF", other.stdout)
                        self.assertEqual(store.execute_strict("SELECT * FROM delivery"), ledger)

    def test_strict_preview_does_not_propagate_unrelated_compose_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            with closing(Store(str(Path(tmp) / "fleet.db"))) as store:
                with patch("prebrief.inject._compose", side_effect=RuntimeError("incidental detail")):
                    self.assertEqual(
                        compose(store, "reviewer", "session", preview=True, strict_preview=True),
                        "",
                    )

    def test_explicit_blank_project_fails_before_scope_fallback_or_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            missing = Path(tmp) / "unexpected.db"
            with closing(Store(str(db))) as store:
                def run(*args):
                    return subprocess.run(
                        [sys.executable, "-m", "prebrief", *args],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )

                for project in ("", " \t ", "\u00a0"):
                    for command in (("brief",), ("payload", "reader", "s", "--preview"),
                                    ("payload", "reader", "s")):
                        with self.subTest(project=project, command=command):
                            result = run(*command, "--db", str(db), "--project", project)
                            self.assertEqual(result.returncode, 2, result)
                            self.assertEqual(result.stdout, "")
                            self.assertIn("--project: project label cannot be blank", result.stderr)
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])
                self.assertEqual(run("payload", "reader", "s", "--db", str(missing),
                                     "--project", "").returncode, 2)
                self.assertFalse(missing.exists())

                for flags in ((), ("--project", "default")):
                    preview = run("payload", "reader", "s", "--preview", "--db", str(db), *flags)
                    self.assertEqual(preview.returncode, 0, preview.stderr)
                    self.assertIn("Scope: project 'default'", preview.stdout)
                operator = run("brief", "--db", str(db))
                scoped = run("brief", "--db", str(db), "--project", "default")
                self.assertEqual(operator.returncode, 0, operator.stderr)
                self.assertEqual(scoped.returncode, 0, scoped.stderr)
                self.assertIn("operator view", operator.stdout)
                self.assertIn("Scope: project 'default'", scoped.stdout)
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])
                actual = run("payload", "reader", "s", "--db", str(db))
                self.assertEqual(actual.returncode, 0, actual.stderr)
                self.assertTrue(store.execute_strict("SELECT * FROM delivery"))

    def test_empty_db_override_never_consumes_configured_store_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "configured.db"
            store = Store(str(db))
            try:
                make_decision(store, "author", "s", "format", "UTF-8 CSV", project="example")
                project_events(store)

                def payload(*flags):
                    return subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reviewer", "session",
                         "--project", "example", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PREBRIEF_DB": str(db), "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )

                rejected = payload("--db", "")
                self.assertEqual(rejected.returncode, 1, rejected)
                self.assertIn("empty database path", rejected.stderr)
                self.assertEqual(rejected.stdout, "")
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])
                # Omitting --db intentionally selects the configured store.
                first = payload()
                self.assertEqual(first.returncode, 0, first.stderr)
                self.assertIn("UTF-8 CSV", first.stdout)
                self.assertTrue(store.execute_strict("SELECT * FROM delivery"))
            finally:
                store.close()

    def test_cli_preview_preserves_first_contact_and_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "example.db"
            other = Path(tmp) / "unused.db"
            store = Store(str(db))
            try:
                def payload(*flags):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief.cli", "payload", "reviewer", "session",
                         "--db", str(db), "--project", "example", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PREBRIEF_DB": str(other), "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return result.stdout

                def ledger():
                    return store.execute_strict("SELECT * FROM delivery ORDER BY agent_id, item_ref")

                make_decision(store, "author", "s", "format", "UTF-8 CSV", project="example")
                make_decision(store, "author", "s", "other", "other-only", project="unrelated")
                project_events(store)
                first = payload("--preview")
                self.assertIn("UTF-8 CSV", first)
                self.assertNotIn("other-only", first)
                self.assertEqual(ledger(), [])
                self.assertIn("UTF-8 CSV", payload())
                before = ledger()
                self.assertTrue(before)
                self.assertIn("fleet unchanged", payload("--preview"))
                self.assertEqual(ledger(), before)
                make_decision(store, "author", "s", "sort", "invoice order", project="example")
                project_events(store)
                self.assertIn("invoice order", payload("--preview"))
                self.assertEqual(ledger(), before)
                self.assertIn("invoice order", payload())
                self.assertIn("fleet unchanged", payload())
                self.assertFalse(other.exists())
            finally:
                store.close()

    def test_recurring_attention_snapshot_reports_a_shift_not_a_repeat(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(*flags):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reviewer", "session",
                         "--db", str(db), "--project", "demo", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return result.stdout

                def add(actor, question):
                    return store.event("observation", actor, "notes",
                                       {"traversal": True, "q": question}, project="demo")

                def expire(eid):
                    store.execute_strict("UPDATE events SET ts=? WHERE id=?",
                                         (time.time() - 48 * 3600, eid))

                def snapshots():
                    return store.execute_strict(
                        "SELECT item_ref, watermark, delivered_at FROM delivery "
                        "WHERE agent_id='reviewer' AND item_ref LIKE 'attention:%' "
                        "ORDER BY watermark, item_ref")

                payload()  # first contact before the first survey question
                add("first", "Where are the blank labels?")
                self.assertIn("FLEET ATTENTION (24h):\n  1x :: Where are the blank labels?",
                              payload())
                b = add("second", "Where are the envelopes?")
                # A delayed observation can enter this window later but leave
                # it first. Keep the first question live and age out only B.
                store.execute_strict("UPDATE events SET ts=? WHERE id=?",
                                     (time.time() - 23 * 3600, b))
                self.assertIn("FLEET ATTENTION (24h):\n  1x :: Where are the envelopes?",
                              payload())
                # A clock tie must not decide which summary was last.
                store.execute_strict(
                    "UPDATE delivery SET delivered_at=1 WHERE item_ref LIKE 'attention:%'")
                expire(b)  # Move outside the window without adding a delta event.
                before = snapshots()
                self.assertEqual([row[1:] for row in before], [(1, 1.0), (2, 1.0)])
                returning = "FLEET ATTENTION (24h):\n  1x :: Where are the blank labels?"
                self.assertIn(returning, payload("--preview"))
                self.assertEqual(snapshots(), before)
                self.assertIn(returning, payload())
                after = snapshots()
                self.assertEqual(len(after), 2)
                self.assertEqual(after[-1][:2], (before[0][0], 3))
                self.assertIn("fleet unchanged", payload())
                self.assertEqual(snapshots(), after)

    def test_attention_history_is_independent_for_same_agent_across_projects(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(project, *flags):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reviewer", "session",
                         "--db", str(db), "--project", project, *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return result.stdout

                payload("labels-fixture")
                phases = (("labels-fixture", "Where are the labels?"),
                          ("cards-fixture", "Where are the cards?"))
                for project, question in phases:
                    store.event("observation", "writer", project,
                                {"traversal": True, "q": question}, project=project)
                    self.assertIn("FLEET ATTENTION (24h):\n  1x :: " + question,
                                  payload(project))

                for project, _ in phases * 2:
                    self.assertIn("fleet unchanged", payload(project, "--preview"))
                    self.assertIn("fleet unchanged", payload(project))
                rows = store.execute_strict(
                    "SELECT item_ref, watermark FROM delivery "
                    "WHERE agent_id='reviewer' AND item_ref LIKE 'attention:%'")
                self.assertEqual(len(rows), 2)
                self.assertEqual([ordinal for _, ordinal in rows], [1, 1])
                for ref, _ in rows:
                    self.assertRegex(ref, r"^attention:v2:[0-9a-f]{64}:[0-9a-f]{16}$")

    def test_first_handoff_distinguishes_goal_status_from_child_totals(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                block = open_plan(store, "lead", "s", "Print handouts", project="demo")
                opened = open_plan(store, "lead", "s", "Pack handouts", project="demo")
                claimed = open_plan(store, "lead", "s", "Check labels", project="demo")
                done = open_plan(store, "lead", "s", "Choose paper", project="demo")
                for goal, title in ((block, "Queue printer"), (opened, "Find cartons")):
                    open_plan(store, "lead", "s", title, kind="step",
                              root_id=goal, project="demo")
                set_plan_status(store, "lead", "s", block, "block", project="demo")
                set_plan_status(store, "lead", "s", claimed, "claim", project="demo")
                set_plan_status(store, "lead", "s", done, "done", project="demo")
                project_events(store)
                for command in (("brief",), ("payload", "reader", "s", "--preview")):
                    with self.subTest(command=command):
                        result = subprocess.run(
                            [sys.executable, "-m", "prebrief", *command, "--db", str(db),
                             "--project", "demo"],
                            cwd=Path(__file__).resolve().parents[1],
                            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                            capture_output=True, encoding="utf-8", timeout=10,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)
                        totals = "open=1 done=0 claimed=0 blocked=0"
                        self.assertIn(f'build:{block} "Print handouts" {totals} goal=blocked',
                                      result.stdout)
                        self.assertIn(f'build:{opened} "Pack handouts" {totals} goal=open',
                                      result.stdout)
                        self.assertIn(f'build:{claimed} "Check labels" open=0 done=0 '
                                      'claimed=0 blocked=0 goal=claimed', result.stdout)
                        self.assertNotIn(f'build:{done} "Choose paper"', result.stdout)
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])

    def test_task_inline_goal_counts_as_emitted_only_if_its_line_fits(self):
        tiny = """
import sys
from prebrief import inject
from prebrief.cli import main
inject.BUDGET = int(sys.argv.pop(1))
raise SystemExit(main())
"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(agent, *flags, budget=None):
                    entry = ["-c", tiny, str(budget)] if budget else ["-m", "prebrief"]
                    result = subprocess.run(
                        [sys.executable, *entry, "payload", agent, "s", "--db", str(db),
                         "--project", "workshop", "--task", "glaze", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    return result.stdout

                def refs(agent):
                    return {r[0] for r in store.execute_strict(
                        "SELECT item_ref FROM delivery WHERE agent_id=?", (agent,))}

                goal = open_plan(store, "lead", "s", "Glaze handoff", project="workshop")
                for n in range(5):
                    open_plan(store, "lead", "s", f"Newer work {n} " + "a" * 150,
                              project="workshop")
                project_events(store)
                displayed = f"[node:{goal}/goal] Glaze handoff [open]"
                ref = f"build:{goal}"
                preview = payload("reader", "--preview")
                self.assertIn(displayed, preview)
                self.assertNotIn(f'{ref} "Glaze handoff"', preview)
                self.assertEqual(refs("reader"), set())
                actual = payload("reader")
                self.assertIn(displayed, actual)
                self.assertNotIn(f'{ref} "Glaze handoff"', actual)
                self.assertIn("fleet unchanged", payload("reader", "--preview"))
                self.assertIn(ref, refs("reader"))

                # Cut inside the goal row, just after the matched block's header.
                from prebrief.inject import TRUST_FOOTER

                budget = (preview.index("  " + displayed) + len(TRUST_FOOTER) + 1
                          + len("  (truncated at budget)") + 8)
                constrained = payload("limited-reader", budget=budget)
                self.assertIn("HOW TO GO DEEPER", constrained)
                self.assertIn("YOUR BUILD (matched 'Glaze handoff')", constrained)
                self.assertNotIn(displayed, constrained)
                self.assertNotIn(ref, refs("limited-reader"))
                self.assertIn(f'NEW BUILD {ref} "Glaze handoff"', payload("limited-reader", "--preview"))

    def test_returning_handoff_retires_a_previously_emitted_shared_decision(self):
        from prebrief import supersede_decision

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(*flags, agent="reader"):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", agent, "s",
                         "--db", str(db), "--project", "receiving", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    return result.stdout

                def ledger():
                    return store.execute_strict("SELECT * FROM delivery ORDER BY item_ref")

                shared = make_decision(store, "lead", "s", "Handout size", "A4",
                                       project="source", shared=1)
                private = make_decision(store, "lead", "s", "Internal layout", "Draft",
                                        project="source")
                removed = make_decision(store, "lead", "s", "Poster paper", "Heavy",
                                        project="source", shared=1)
                project_events(store)
                initial = payload()
                self.assertIn(f"[from project:source] d{shared} [Handout size] A4", initial)
                self.assertIn(f"d{removed} [Poster paper] Heavy", initial)
                self.assertIn(f"d{shared} [Handout size] A4", payload(agent="other-reader"))
                self.assertIn("fleet unchanged", payload("--preview"))
                retirement = supersede_decision(store, "lead", "s", shared,
                                               reason="Internal reason", project="source")
                supersede_decision(store, "lead", "s", private, project="source")
                make_decision(store, "lead", "s", "Poster paper", "Revised confidential",
                              decision_id=removed, project="source", shared=0)
                supersede_decision(store, "lead", "s", removed,
                                   reason="Private withdrawal", project="source")
                project_events(store)
                self.assertEqual(store.execute_strict(
                    "SELECT status, shared FROM decision WHERE id=?", (removed,)),
                    [("superseded", 0)])
                before = ledger()
                expected = f"[from project:source] RETIRED DECISION d{shared} (superseded)"
                first = payload("--preview")
                self.assertIn(expected, first)
                self.assertNotIn(f"e{retirement} decision.supersede", first)
                self.assertNotIn("Internal reason", first)
                self.assertNotIn("Internal layout", first)
                self.assertNotIn(f"RETIRED DECISION d{private}", first)
                self.assertNotIn(f"d{removed} ", first)
                self.assertNotIn("Poster paper", first)
                self.assertNotIn("Revised confidential", first)
                self.assertNotIn("Private withdrawal", first)
                self.assertEqual(ledger(), before)
                self.assertIn(expected, payload())
                self.assertIn("fleet unchanged", payload("--preview"))
                self.assertIn(expected, payload("--preview", agent="other-reader"))
                self.assertIn(expected, payload(agent="other-reader"))
                self.assertIn("fleet unchanged", payload("--preview", agent="other-reader"))
                fresh = payload(agent="fresh-reader")
                self.assertIn("FLEET BRIEF", fresh)
                self.assertNotIn("RETIRED DECISION", fresh)
                self.assertNotIn("Handout size", fresh)
                self.assertIn("fleet unchanged", payload("--preview", agent="fresh-reader"))

    def test_retirement_that_does_not_fit_is_not_marked_emitted(self):
        from prebrief import supersede_decision

        tight_cli = """
from prebrief import inject
from prebrief.cli import main
inject.DELTA_BUDGET = 1
inject.ITEM_CHARS = 150
inject._curated = lambda *args: None
raise SystemExit(main())
"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(*flags, tight=False):
                    entry = ["-c", tight_cli] if tight else ["-m", "prebrief"]
                    result = subprocess.run(
                        [sys.executable, *entry, "payload", "reader", "s",
                         "--db", str(db), "--project", "receiving", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    return result.stdout

                def receipt():
                    return store.execute_strict(
                        "SELECT item_ref FROM delivery WHERE item_ref=?", (ref,))

                shared = make_decision(store, "lead", "s", "Paper", "matte",
                                       project="source", shared=1)
                project_events(store)
                self.assertIn(f"d{shared} [Paper] matte", payload())
                supersede_decision(store, "lead", "s", shared, project="source")
                other = store.event("observation", "reviewer-" * 8, "s",
                                    {"text": "labels"}, project="receiving")
                project_events(store)
                ref = f"decision-retirement:{shared}"
                notice = f"RETIRED DECISION d{shared} (superseded)"
                constrained = payload(tight=True)
                self.assertIn(f"e{other} observation", constrained)
                self.assertNotIn(notice, constrained)
                self.assertEqual(receipt(), [])
                self.assertIn(notice, payload("--preview"))
                self.assertEqual(receipt(), [])
                self.assertIn(notice, payload())
                self.assertEqual(receipt(), [(ref,)])
                self.assertIn("fleet unchanged", payload("--preview"))

    def test_handoff_labels_standing_build_scope_without_exposing_hidden_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(*flags):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reviewer", "session",
                         "--db", str(db), "--project", "receiving", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    return result.stdout

                previous = open_plan(store, "lead", "s", "Old labels", project="receiving")
                current = open_plan(store, "lead", "s", "Current labels", project="receiving")
                hidden = open_plan(store, "lead", "s", "Private recipe", project="source")
                set_plan_status(store, "lead", "s", previous, "done", project="receiving")
                old = make_decision(store, "lead", "s", "Label color", "red",
                                    scope_root=previous, project="receiving")
                new = make_decision(store, "lead", "s", "Label color", "blue",
                                    scope_root=current, project="receiving")
                shared = make_decision(store, "lead", "s", "Label color", "green",
                                       scope_root=hidden, shared=1, project="source")
                unscoped = make_decision(store, "lead", "s", "Shelf", "top",
                                         project="receiving")
                project_events(store)
                first = payload("--preview")
                self.assertIn(f"d{old} [Label color] red [scope: build:{previous} done]", first)
                self.assertIn(f"d{new} [Label color] blue [scope: build:{current} active]", first)
                self.assertIn(f"[from project:source] d{shared} [Label color] green "
                              "[scope: build unavailable]", first)
                self.assertIn(f"d{unscoped} [Shelf] top\n", first)
                self.assertNotIn(f"build:{hidden}", first)
                self.assertNotIn("Private recipe", first)
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])
                self.assertIn(f"d{old} [Label color] red [scope: build:{previous} done]", payload())

                added = make_decision(store, "lead", "s", "Label tape", "paper",
                                      scope_root=current, project="receiving")
                project_events(store)
                loud_source = "studio-" + "s" * 57
                long_goal = open_plan(store, "lead", "s", "Shared long title",
                                      project=loud_source, shared=1)
                long_decision = make_decision(
                    store, "lead", "s", "t" * 120, "c" * 70, binds="b" * 60,
                    scope_root=long_goal, origin="o" * 63, project=loud_source, shared=1)
                project_events(store)
                delta = payload("--preview")
                self.assertIn(f"[scope: build:{current} active] "
                              f"NEW DECISION d{added} [Label tape] paper", delta)
                line = next(ln for ln in delta.splitlines()
                            if f"NEW DECISION d{long_decision} " in ln)
                self.assertTrue(line.startswith(f"[scope: build:{long_goal} active] "))
                self.assertTrue(line.endswith("..."))

    def test_task_inline_discloses_scoped_row_caps_without_consuming_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def preview(task):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reviewer", "session",
                         "--db", str(db), "--project", "receiving", "--task", task, "--preview"],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    return result.stdout

                goal = open_plan(store, "lead", "s", "Glaze recipe handoff",
                                 project="source", shared=1)
                steps = [
                    open_plan(store, "lead", "s", f"Public step {i}",
                              kind="step", root_id=goal, project="source", shared=1)
                    for i in range(13)
                ]
                open_plan(store, "lead", "s", "Hidden step", kind="step", root_id=goal,
                          project="source")
                rules = [
                    make_decision(store, "lead", "s", f"Public rule {i}", "follow",
                                  scope_root=goal, project="source", shared=1)
                    for i in range(7)
                ]
                make_decision(store, "lead", "s", "Hidden decision", "internal",
                              scope_root=goal, project="source")
                open_plan(store, "lead", "s", "Envelope check", project="receiving")
                project_events(store)

                text = preview("Glaze")
                self.assertIn("YOUR BUILD ([from project:source] matched 'Glaze recipe handoff')",
                              text)
                self.assertIn("Inline limits: 14 plan rows (cap 12); "
                              "7 standing decisions (cap 6).", text)
                self.assertIn(f"[node:{steps[10]}/step]", text)
                self.assertNotIn(f"[node:{steps[11]}/step]", text)
                self.assertIn(f"[decision:{rules[5]}]", text)
                self.assertNotIn(f"[decision:{rules[6]}]", text)
                self.assertNotIn("Hidden step", text)
                self.assertNotIn("Hidden decision", text)
                small = preview("Envelope")
                self.assertIn("YOUR BUILD", small)
                self.assertNotIn("Inline limits:", small)
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])

    def test_cli_fails_when_output_flushes_but_delivery_cannot_be_recorded(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def payload(*flags):
                    return subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reader", "s",
                         "--db", str(db), "--project", "demo", *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )

                def ledger():
                    return dict(store.execute_strict(
                        "SELECT item_ref, watermark FROM delivery WHERE agent_id='reader'"))

                def fault(ref, action="ABORT, 'fixture write fault'"):
                    store.execute_strict(
                        f"CREATE TRIGGER fixture_fail BEFORE INSERT ON delivery "
                        f"WHEN NEW.item_ref='{ref}' BEGIN SELECT RAISE({action}); END")

                fault("manual")
                first = payload()
                self.assertEqual(first.returncode, 1, first)
                self.assertIn("FLEET BRIEF", first.stdout)
                self.assertIn("payload was emitted but delivery recording is incomplete", first.stderr)
                self.assertNotIn("fixture write fault", first.stderr)
                self.assertEqual(ledger(), {"wm": 0})
                preview = payload("--preview")
                self.assertEqual(preview.returncode, 0, preview.stderr)
                self.assertIn("FLEET BRIEF", preview.stdout)
                self.assertEqual(ledger(), {"wm": 0})
                store.execute_strict("DROP TRIGGER fixture_fail")
                self.assertEqual(payload().returncode, 0)
                self.assertEqual(ledger(), {"manual": 0, "wm": 0})

                eid = store.event("observation", "lead", "s", {"work": "labels"},
                                  project="demo")
                fault("wm")
                delta = payload()
                self.assertEqual(delta.returncode, 1, delta)
                self.assertIn(f"e{eid} observation", delta.stdout)
                self.assertIn("payload was emitted but delivery recording is incomplete", delta.stderr)
                self.assertNotIn("fixture write fault", delta.stderr)
                self.assertEqual(ledger()["wm"], 0)
                store.execute_strict("DROP TRIGGER fixture_fail")
                # A silently ignored write must not turn the old row into a
                # receipt for a requested, newer watermark.
                fault("wm", "IGNORE")
                ignored = payload()
                self.assertEqual(ignored.returncode, 1, ignored)
                self.assertIn(f"e{eid} observation", ignored.stdout)
                self.assertEqual(ledger()["wm"], 0)
                store.execute_strict("DROP TRIGGER fixture_fail")
                retry = payload()
                self.assertEqual(retry.returncode, 0, retry.stderr)
                self.assertIn(f"e{eid} observation", retry.stdout)
                self.assertEqual(ledger()["wm"], eid)
                self.assertIn("fleet unchanged", payload("--preview").stdout)

    def test_cli_output_failure_leaves_first_contact_and_delta_retryable(self):
        # Portable stdout fault at the real CLI's flush boundary.
        fail_flush = """
import io
import sys
from prebrief.cli import main
class FailedOutput(io.StringIO):
    def flush(self):
        raise OSError("fixture stdout fault")
original_stdout = sys.stdout
sys.stdout = FailedOutput()
try:
    code = main()
finally:
    sys.stdout = original_stdout
raise SystemExit(code)
"""
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                args = ["payload", "reviewer", "s", "--project", "demo", "--db", str(db)]

                def run(*flags, simulate_failure=False, stdout_encoding="utf-8"):
                    entry = ["-c", fail_flush] if simulate_failure else ["-m", "prebrief"]
                    return subprocess.run(
                        [sys.executable, *entry, *args, *flags],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": stdout_encoding},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )

                def ledger():
                    return store.execute_strict("SELECT * FROM delivery ORDER BY item_ref")

                def failed(*flags, ascii_only=False):
                    result = run(*flags, simulate_failure=not ascii_only,
                                 stdout_encoding="ascii:strict" if ascii_only else "utf-8")
                    self.assertNotEqual(result.returncode, 0, result)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("could not write stdout; delivery was not recorded", result.stderr)
                    self.assertNotIn("fixture stdout fault", result.stderr)
                    self.assertNotIn("Traceback", result.stderr)

                failed()
                failed("--preview")
                failed(ascii_only=True)  # Actual python -m, not the fault wrapper.
                self.assertEqual(ledger(), [])
                actual = run()
                self.assertEqual(actual.returncode, 0, actual)
                self.assertIn("FLEET BRIEF", actual.stdout)
                before = ledger()
                self.assertTrue(before)
                self.assertIn("fleet unchanged", run("--preview").stdout)
                eid = store.event("observation", "lead", "s", {"text": "add labels"},
                                  project="demo")
                failed()
                failed(ascii_only=True)
                self.assertEqual(ledger(), before)
                retry = run()
                self.assertEqual(retry.returncode, 0, retry)
                self.assertIn(f"e{eid} observation", retry.stdout)
                self.assertIn("fleet unchanged", run("--preview").stdout)

    def test_first_contact_does_not_consume_unprojected_completion(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                def run(*args):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", *args, "--db", str(db)],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    return result.stdout

                def payload(*flags):
                    return run("payload", "reviewer", "session", "--project", "demo", *flags)

                def ledger():
                    return dict(store.execute_strict(
                        "SELECT item_ref, watermark FROM delivery WHERE agent_id='reviewer'"))

                goal = open_plan(store, "lead", "s", "Label the handout", project="demo")
                self.assertIn("projected:", run("project"))
                done = set_plan_status(store, "lead", "s", goal, "done", project="demo")
                store.event("observation", "other", "s", {"text": "other project"},
                            project="neighbors")
                preview = payload("--preview")
                self.assertEqual(ledger(), {})
                self.assertIn(f'build:{goal} "Label the handout"', preview)
                self.assertIn("Projection lag: 1 event in this project", preview)
                actual = payload()
                self.assertIn("Projection lag: 1 event in this project", actual)
                self.assertEqual(ledger()["wm"], goal)
                self.assertEqual(store.execute_strict(
                    "SELECT status FROM plan_node WHERE id=?", (goal,)), [("open",)])

                self.assertIn("projected:", run("project"))
                returning = payload("--preview")
                self.assertIn(f"e{done} plan.done", returning)
                self.assertNotIn("other project", returning)
                self.assertIn(f"e{done} plan.done", payload())
                self.assertEqual(ledger()["wm"], done)
                self.assertIn("fleet unchanged", payload("--preview"))

    def test_first_contact_reads_an_uninitialized_projection_without_creating_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.db"
            with closing(Store(str(db))) as store:
                store.event("observation", "lead", "s", {"text": "new label"},
                            project="demo")
                store.event("observation", "other", "s", {"text": "unrelated"},
                            project="neighbors")
                def payload(project, *flags):
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief", "payload", "reader", "s",
                         "--project", project, *flags, "--db", str(db)],
                        cwd=Path(__file__).resolve().parents[1],
                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                        capture_output=True, encoding="utf-8", timeout=10,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stderr, "")
                    return result.stdout

                def projector_state():
                    return store.execute_strict(
                        "SELECT name FROM sqlite_master WHERE name='projector_state'")

                self.assertEqual(projector_state(), [])
                self.assertNotIn("Projection lag", payload("empty-project", "--preview"))
                self.assertIn("Projection lag: 1 event in this project",
                              payload("demo", "--preview"))
                self.assertEqual(store.execute_strict("SELECT * FROM delivery"), [])
                self.assertIn("Projection lag: 1 event in this project", payload("demo"))
                self.assertEqual(store.execute_strict(
                    "SELECT watermark FROM delivery WHERE item_ref='wm'"), [(0,)])
                self.assertEqual(projector_state(), [])

    def test_returning_payload_announces_active_goals_without_reviving_closed_goals(self):
        with tempfile.TemporaryDirectory() as tmp, closing(Store(str(Path(tmp) / "fleet.db"))) as store:
            db = Path(tmp) / "fleet.db"

            def payload(*flags):
                result = subprocess.run(
                    [sys.executable, "-m", "prebrief", "payload", "reviewer", "s",
                     "--db", str(db), "--project", "demo", *flags],
                    cwd=Path(__file__).resolve().parents[1],
                    capture_output=True, encoding="utf-8", timeout=10,
                    env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                return result.stdout

            def ledger():
                return dict(store.execute_strict(
                    "SELECT item_ref, watermark FROM delivery WHERE agent_id='reviewer'"))

            closed = open_plan(store, "lead", "s", "Closed glaze pilot", project="demo")
            set_plan_status(store, "lead", "s", closed, "done", project="demo")
            abandoned = open_plan(store, "lead", "s", "Abandoned clay supplier",
                                  status="abandoned", project="demo")
            initial = open_plan(store, "lead", "s", "Prepare kiln", project="demo")
            project_events(store)
            first = payload()
            self.assertIn(f'build:{initial} "Prepare kiln"', first)
            before = ledger()
            self.assertIn(f"build:{initial}", before)

            completion = set_plan_status(store, "lead", "s", initial, "done", project="demo")
            active = open_plan(store, "lead", "s", "Check kiln sensor", status="blocked", project="demo")
            shared = open_plan(store, "lead", "s", "Shared firing guide", project="neighbors", shared=1)
            project_events(store)
            preview = payload("--preview")
            self.assertIn(f'e{completion} plan.done', preview)
            self.assertIn(f'NEW BUILD build:{active} "Check kiln sensor" [blocked]', preview)
            self.assertIn(f'[from project:neighbors] NEW BUILD build:{shared}', preview)
            self.assertNotIn("Closed glaze pilot", preview)
            self.assertNotIn("Abandoned clay supplier", preview)
            self.assertEqual(ledger(), before)
            self.assertEqual(payload(), preview)
            refs = ledger().keys()
            self.assertIn(f"build:{active}", refs)
            self.assertIn(f"build:{shared}", refs)
            self.assertNotIn(f"build:{closed}", refs)
            self.assertNotIn(f"build:{abandoned}", refs)
            self.assertIn("fleet unchanged", payload("--preview"))

    def test_overlapping_cli_payloads_cannot_rewind_the_recipient_watermark(self):
        # The wrapper only pauses the older call at its real ledger write.
        # Both scheduled calls still enter the same CLI and use real SQLite.
        pause = """
import sys
import time
from pathlib import Path
from prebrief import inject
from prebrief.cli import main

ready, proceed = map(Path, sys.argv[1:3])
record = inject._mark

def delayed(*args):
    ready.touch()
    deadline = time.monotonic() + 8
    while not proceed.exists():
        if time.monotonic() > deadline:
            raise SystemExit("timed out waiting for the newer payload")
        time.sleep(0.01)
    return record(*args)

inject._mark = delayed
raise SystemExit(main(sys.argv[3:]))
"""
        with tempfile.TemporaryDirectory() as tmp, closing(Store(str(Path(tmp) / "fleet.db"))) as store:
            root = Path(tmp)
            args = ["payload", "reviewer", "s", "--db", str(root / "fleet.db"),
                    "--project", "demo"]
            options = {
                "cwd": Path(__file__).resolve().parents[1],
                "encoding": "utf-8",
                "env": {**os.environ, "PYTHONIOENCODING": "utf-8"},
            }

            def payload(*flags):
                result = subprocess.run([sys.executable, "-m", "prebrief", *args, *flags],
                                        capture_output=True, timeout=8, check=True, **options)
                self.assertEqual(result.stderr, "")
                return result.stdout

            def watermark():
                return store.execute_strict(
                    "SELECT watermark FROM delivery WHERE agent_id='reviewer' AND item_ref='wm'")[0][0]

            self.assertIn("FLEET BRIEF", payload())
            first = store.event("observation", "lead", "s", {"state": "first"}, project="demo")
            ready, proceed = root / "ready", root / "proceed"
            with subprocess.Popen([sys.executable, "-c", pause, str(ready), str(proceed), *args],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, **options) as older:
                try:
                    deadline = time.monotonic() + 5
                    while not ready.exists() and older.poll() is None and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(ready.exists(), "older payload did not reach the write barrier")
                    second = store.event("observation", "lead", "s", {"state": "second"}, project="demo")
                    self.assertGreater(second, first)
                    self.assertIn(f"e{second} observation", payload())
                    self.assertEqual(watermark(), second)
                finally:
                    proceed.touch()
                earlier, errors = older.communicate(timeout=8)
                self.assertEqual(older.returncode, 0, errors)
                self.assertEqual(errors, "")
                self.assertIn(f"e{first} observation", earlier)
                self.assertNotIn(f"e{second} observation", earlier)
            self.assertEqual(watermark(), second, "the older payload rewound the watermark")
            self.assertIn("fleet unchanged", payload("--preview"))

    def test_oversized_preview_never_asks_a_curator(self):
        store = Store(":memory:")
        self.addCleanup(store.close)
        compose(store, "reviewer", "session")
        before = store.execute_strict("SELECT * FROM delivery")
        for i in range(30):
            store.event("observation", "author", "s", {"i": i, "note": "x" * 150})
        with patch("prebrief.inject.DELTA_BUDGET", 500), \
                patch("prebrief.inject._curated", return_value=None) as curator:
            text = compose(store, "reviewer", "session", preview=True)
            self.assertIn("FLEET UPDATE", text)
            self.assertEqual(store.execute_strict("SELECT * FROM delivery"), before)
            curator.assert_not_called()
            # Same oversized input normally triggers curation; simulate an
            # unavailable model and compare its deterministic fallback.
            self.assertEqual(compose(store, "reviewer", "session"), text)
            curator.assert_called_once()

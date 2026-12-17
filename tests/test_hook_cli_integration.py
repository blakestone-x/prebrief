"""Subprocess regressions for hook identity, enrollment, and doctor CLI."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from prebrief import __version__, assert_claim, cli, doctor, project_events
from prebrief.store import Store

ROOT = Path(__file__).resolve().parents[1]
HOOK = ROOT / "prebrief" / "hook.py"


class HookCliIntegration(unittest.TestCase):
    def _env(self, db: Path, project: str) -> dict[str, str]:
        env = os.environ.copy()
        env.update({
            "PREBRIEF_DB": str(db),
            "PREBRIEF_PROJECT": project,
            "PYTHONIOENCODING": "utf-8",
        })
        old = env.get("PYTHONPATH")
        env["PYTHONPATH"] = str(ROOT) if not old else str(ROOT) + os.pathsep + old
        return env

    def _run_hook(
        self, db: Path, cwd: Path, project: str, session: str,
        event_name: str = "SessionStart",
    ) -> subprocess.CompletedProcess[str]:
        event = {
            "hook_event_name": event_name,
            "session_id": session,
            "cwd": str(cwd),
        }
        return subprocess.run(
            [sys.executable, str(HOOK)], input=json.dumps(event),
            cwd=str(cwd), env=self._env(db, project),
            capture_output=True, text=True, encoding="utf-8",
            timeout=30, check=False,
        )

    def test_prompt_emits_update_mentioning_unchanged_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            db = root / "hook.db"
            args = (db, root, "demo", "reader")
            start = self._run_hook(*args)
            self.assertIn("SessionStart", start.stdout, start.stderr)
            with closing(Store(str(db))) as store:
                eid = store.event("observation", "peer", "writer",
                                  {"note": "schema unchanged, migrate clients"},
                                  project="demo")
                self.assertGreater(eid, 0)

            update = self._run_hook(*args, "UserPromptSubmit")
            self.assertEqual(update.returncode, 0, update.stderr)
            with closing(Store(str(db))) as store:
                watermark = store.execute_strict(
                    "SELECT watermark FROM delivery WHERE item_ref='wm'")[0][0]
                self.assertEqual(watermark, eid)
            self.assertTrue(update.stdout, update.stderr)
            output = json.loads(update.stdout)["hookSpecificOutput"]
            self.assertEqual(output["hookEventName"], "UserPromptSubmit")
            self.assertIn("schema unchanged, migrate clients", output["additionalContext"])

            quiet = self._run_hook(*args, "UserPromptSubmit")
            self.assertEqual((quiet.returncode, quiet.stdout, quiet.stderr), (0, "", ""))

    def test_full_session_and_project_identity(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-hook-") as temp:
            root = Path(temp)
            project_a, project_b = root / "project-a", root / "project-b"
            project_a.mkdir()
            project_b.mkdir()
            db = root / "hook.db"
            # Different only AFTER the old 36-character truncation boundary.
            first, second = "12345678" + "a" * 32 + "-one", "12345678" + "a" * 32 + "-two"
            cases = (
                (project_a, "tenant-a", first),
                (project_a, "tenant-a", second),
                (project_b, "tenant-b", first),
            )
            for cwd, project, session in cases:
                result = self._run_hook(db, cwd, project, session)
                self.assertEqual(result.returncode, 0, result.stderr)
                output = json.loads(result.stdout)["hookSpecificOutput"]
                self.assertEqual(output["hookEventName"], "SessionStart")
                self.assertIn(f"project '{project}'", output["additionalContext"])

            store = Store(str(db))
            try:
                events = store.execute_strict(
                    "SELECT actor, project, session FROM events "
                    "WHERE kind='session.start'"
                )
                self.assertEqual(len(events), 3)
                self.assertEqual({(row[1], row[2]) for row in events}, {
                    (project, session) for _, project, session in cases
                })
                agents = {row[0] for row in events}
                self.assertEqual(len(agents), 3)
                self.assertEqual(
                    {row[0] for row in store.execute_strict(
                        "SELECT agent_id FROM awareness")}, agents,
                )
                self.assertEqual(
                    {row[0] for row in store.execute_strict(
                        "SELECT DISTINCT agent_id FROM delivery")}, agents,
                )
            finally:
                store.close()

    def test_bare_hook_script_uses_cwd_without_override(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-cwd-") as temp:
            root = Path(temp)
            project = root / "cwd-project"
            project.mkdir()
            result = self._run_hook(root / "hook.db", project, "", "cwd-session")
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("project 'cwd-project'", payload)

    def test_enroll_requires_an_explicit_existing_directory(self) -> None:
        for target in ("", "typo/project", "a-file"):
            for flags in ([], ["--remove"]):
                with self.subTest(target=target, flags=flags), tempfile.TemporaryDirectory() as temp:
                    root = Path(temp)
                    (root / "a-file").touch()
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief.cli", "enroll", target, *flags],
                        cwd=temp, env=self._env(root / "test.db", "target-tests"),
                        capture_output=True, text=True, encoding="utf-8", timeout=30,
                    )
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("existing project directory", result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(list(root.iterdir()), [root / "a-file"])

    def test_enroll_dot_targets_current_project(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            result = subprocess.run(
                [sys.executable, "-m", "prebrief.cli", "enroll", "."],
                cwd=temp, env=self._env(root / "test.db", "target-tests"),
                capture_output=True, text=True, encoding="utf-8", timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((root / ".claude" / "settings.json").is_file())

    def test_enrolled_command_uses_current_python_and_runs_unchanged(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-enroll-") as temp:
            root = Path(temp)
            project = root / "project with spaces"
            project.mkdir()
            db = root / "enrolled.db"
            env = self._env(db, "enrolled-tenant")
            enrolled = subprocess.run(
                [sys.executable, "-m", "prebrief.cli", "enroll", str(project)],
                cwd=str(ROOT), env=env, capture_output=True,
                text=True, encoding="utf-8", timeout=30, check=False,
            )
            self.assertEqual(enrolled.returncode, 0, enrolled.stderr)
            settings = json.loads(
                (project / ".claude" / "settings.json").read_text(encoding="utf-8")
            )
            command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
            self.assertTrue(command.startswith(f'"{sys.executable}" '))
            self.assertIn("hook.py", command)
            event = {
                "hook_event_name": "SessionStart",
                "session_id": "enrolled-session",
                "cwd": str(project),
            }
            invoked = subprocess.run(
                command, input=json.dumps(event), cwd=str(project), env=env,
                shell=True, capture_output=True, text=True, encoding="utf-8",
                timeout=30, check=False,
            )
            self.assertEqual(invoked.returncode, 0, invoked.stderr)
            context = json.loads(invoked.stdout)["hookSpecificOutput"]["additionalContext"]
            self.assertIn("project 'enrolled-tenant'", context)

    def test_remove_preserves_sibling_hooks_and_is_a_noop_on_repeat(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-remove-") as temp:
            root = Path(temp)
            settings = root / ".claude" / "settings.json"
            settings.parent.mkdir()
            before = {"type": "command", "command": 'python "/opt/notprebrief/hook.py"'}
            after = {"type": "command", "command": 'echo "/opt/prebrief/hook.py"'}
            legacy = {"type": "command", "command": r'python "C:\old env\prebrief\hook.py"'}
            current = {"type": "command", "command": cli._hook_command()}
            group = {"matcher": "startup", "hooks": [before, current, after]}
            original = {"hooks": {"SessionStart": [group], "Stop": [{"hooks": [legacy]}]}}
            settings.write_text(json.dumps(original), encoding="utf-8")

            for changed in (True, False):
                result = subprocess.run(
                    [sys.executable, "-m", "prebrief.cli", "enroll", str(root), "--remove"],
                    cwd=str(ROOT), env=self._env(root / "test.db", "remove-tests"),
                    capture_output=True, text=True, encoding="utf-8", timeout=30,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"changed={changed}", result.stdout)
                self.assertEqual(json.loads(settings.read_text(encoding="utf-8")), {
                    "hooks": {"SessionStart": [{"matcher": "startup", "hooks": [before, after]}],
                              "Stop": []},
                })
                backups = list(settings.parent.glob("settings.json.*.bak"))
                self.assertEqual(len(backups), 1)
                self.assertEqual(json.loads(backups[0].read_text(encoding="utf-8")), original)

    def test_enroll_rejects_ambiguous_or_unreadable_json_before_editing(self) -> None:
        ours = json.dumps({"hooks": [{"type": "command", "command": cli._hook_command()}]})
        # The last Stop contains our hook, so a last-key-wins parser would
        # discard the first group on both enrollment and removal.
        duplicate = ('{"hooks":{"Stop":[{"hooks":[{"type":"command","command":"keep"}]}],'
                     '"Stop":[' + ours + ']}}')
        for raw, error in [(duplicate, "duplicate key 'Stop'"), ('{"hooks":', "Expecting value")]:
            for flags in ([], ["--remove"]):
                with self.subTest(error=error, flags=flags), tempfile.TemporaryDirectory() as temp:
                    settings = Path(temp) / ".claude" / "settings.json"
                    settings.parent.mkdir()
                    settings.write_bytes(raw.encode())
                    result = subprocess.run(
                        [sys.executable, "-m", "prebrief.cli", "enroll", temp, *flags],
                        cwd=ROOT, capture_output=True, text=True, timeout=30,
                    )
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(error, result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
                    self.assertEqual(result.stdout, "")
                    self.assertEqual(settings.read_bytes(), raw.encode())
                    self.assertEqual(list(settings.parent.iterdir()), [settings])

    def test_enroll_remove_keeps_both_backups_in_same_second(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-backup-") as temp:
            settings = Path(temp) / ".claude" / "settings.json"
            settings.parent.mkdir()
            original = b'{"hooks": {}, "other": true}'
            settings.write_bytes(original)
            with mock.patch.object(cli.time, "strftime", return_value="20260101000000-"):
                self.assertEqual(cli.main(["enroll", temp]), 0)
                enrolled = settings.read_bytes()
                self.assertNotEqual(original, enrolled)
                self.assertEqual(cli.main(["enroll", temp, "--remove"]), 0)
            backups = settings.parent.glob("settings.json.*.bak")
            self.assertCountEqual([b.read_bytes() for b in backups], [original, enrolled])

    def _run_doctor(
        self, db: Path, env_db: Path,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "prebrief.cli", "doctor",
             "--db", str(db), "--json"],
            cwd=str(ROOT), env=self._env(env_db, "doctor-tests"),
            capture_output=True, text=True, encoding="utf-8",
            timeout=30, check=False,
        )

    def _make_corrupt_cursor(self, db: Path) -> None:
        store = Store(str(db))
        try:
            store.execute_strict(
                "CREATE TABLE projector_state ("
                "id INTEGER PRIMARY KEY CHECK (id=1), "
                "last_event_id INTEGER NOT NULL, updated_at REAL)"
            )
            store.execute_strict(
                "INSERT INTO projector_state "
                "(id, last_event_id, updated_at) VALUES (1, 99, 0)"
            )
            self.assertEqual(store.execute_strict(
                "SELECT id, last_event_id FROM projector_state"), [(1, 99)])
        finally:
            store.close()

    def test_doctor_honors_db_and_propagates_errors(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-doctor-") as temp:
            root = Path(temp)
            clean, corrupt, broken = root / "clean.db", root / "corrupt.db", root / "broken.db"
            Store(str(clean)).close()
            self._make_corrupt_cursor(corrupt)
            broken.write_bytes(b"not a sqlite database")

            clean_result = self._run_doctor(clean, corrupt)
            self.assertEqual(clean_result.returncode, 0, clean_result.stderr)
            self.assertEqual(json.loads(clean_result.stdout)["status"], "ok")

            for path, check_name in (
                (corrupt, "projector.cursor"), (broken, "store.open"),
            ):
                result = self._run_doctor(path, clean)
                self.assertEqual(result.returncode, 1, result.stderr)
                report = json.loads(result.stdout)
                self.assertEqual(report["status"], "error")
                checks = {check["check"]: check for check in report["checks"]}
                self.assertEqual(checks[check_name]["status"], "error")

    def test_doctor_flags_malformed_refs_without_echoing_them(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "ledger.db"
            Store(str(db)).close()
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("INSERT INTO decision(id) VALUES (1)")
                conn.execute("INSERT INTO plan_node(id, kind) VALUES (2, 'goal')")
                conn.executemany(
                    "INSERT INTO delivery(agent_id, item_ref, used_at) VALUES (?, ?, 1)",
                    [("a", "decision:1"), ("b", "decision:1"), ("a", "build:2"),
                     ("a", "manual"), ("a", "wm"), ("a", "attention:abc"),
                     ("a", "build:2-private"), ("a", "decision:")])
            result = self._run_doctor(db, Path(temp) / "unused.db")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn("private", result.stdout)
            checks = {c["check"]: c for c in json.loads(result.stdout)["checks"]}
            self.assertEqual(checks["ledger.referents"]["status"], "warn")
            self.assertIn("5 item refs, 2 unresolved", checks["ledger.referents"]["detail"])

    def test_doctor_checks_ledger_against_the_right_table_in_one_pass(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "ledger.db"
            Store(str(db)).close()
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("INSERT INTO decision(id) VALUES (1)")
                conn.executemany(
                    "INSERT INTO delivery(agent_id, item_ref) VALUES (?, ?)",
                    [(str(i), "decision:1") for i in range(100)] +
                    [("a", "build:1"), ("b", "decision:9223372036854775808")])
            with closing(Store(str(db), read_only=True)) as store:
                queries = []
                store._conn.set_trace_callback(queries.append)
                checks = {c["check"]: c for c in doctor.run(store)}
            self.assertEqual(checks["ledger.referents"]["status"], "warn")
            self.assertIn("102 item refs, 2 unresolved", checks["ledger.referents"]["detail"])
            self.assertLess(len(queries), 100)  # no per-delivery SQL round trips

    def test_doctor_never_creates_a_missing_store(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            fallback = root / "healthy.db"
            Store(str(fallback)).close()
            for db in (root / "typo.db", root / "missing" / "working-copy.db"):
                result = self._run_doctor(db, fallback)
                self.assertEqual(result.returncode, 1, result.stdout)
                report = json.loads(result.stdout)
                self.assertEqual(report["status"], "error")
                self.assertEqual(report["checks"][0]["check"], "store.open")
                self.assertFalse(db.exists())
            self.assertFalse((root / "missing").exists())

    def test_doctor_reports_legacy_columns_without_migration(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "legacy #1.db"
            with closing(sqlite3.connect(db)) as conn:
                conn.execute("CREATE TABLE delivery (agent_id TEXT, item_ref TEXT)")
                conn.execute("INSERT INTO delivery VALUES ('reviewer', 'manual')")
                conn.commit()
            before = db.read_bytes()
            result = self._run_doctor(db, Path(temp) / "unused.db")
            self.assertEqual(result.returncode, 1, result.stdout)
            checks = {c["check"]: c for c in json.loads(result.stdout)["checks"]}
            self.assertIn("delivery.used_at", checks["schema.live_columns"]["detail"])
            self.assertEqual(db.read_bytes(), before)

    def test_doctor_sees_committed_wal_and_pins_one_read_only_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "live.db"
            with closing(Store(str(db))) as writer:
                writer.execute_strict("PRAGMA wal_autocheckpoint=0")
                writer.execute_strict("PRAGMA wal_checkpoint(TRUNCATE)")
                writer.execute_strict("INSERT INTO events(kind) VALUES ('first')")
                self.assertGreater(Path(str(db) + "-wal").stat().st_size, 0)
                with closing(Store(str(db), read_only=True)) as reader:
                    writer.execute_strict("INSERT INTO events(kind) VALUES ('second')")
                    self.assertEqual(reader.execute_strict("SELECT kind FROM events"), [("first",)])
                    with self.assertRaises(sqlite3.OperationalError):
                        reader.execute_strict("DELETE FROM events")
                result = self._run_doctor(db, Path(temp) / "unused.db")
                self.assertEqual(result.returncode, 0, result.stderr)
                checks = {c["check"]: c for c in json.loads(result.stdout)["checks"]}
                self.assertIn("log head 2", checks["projector.cursor"]["detail"])

    def test_doctor_counts_pending_events_not_deduplicated_id_gaps(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "sparse.db"
            with closing(Store(str(db))) as store:
                def append(i):
                    return store.event("observation", "lead", "session", {"i": i})

                first = append(0)
                self.assertEqual(project_events(store)["last_event_id"], first)
                for _ in range(550):
                    self.assertEqual(append(0), first)
                for pending in range(1, 502):
                    head = append(pending)
                    if pending not in (1, 500, 501):
                        continue
                    result = self._run_doctor(db, Path(temp) / "unused.db")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    checks = {c["check"]: c for c in json.loads(result.stdout)["checks"]}
                    cursor = checks["projector.cursor"]
                    self.assertEqual(cursor["status"], "warn" if pending > 500 else "ok")
                    self.assertIn(f"log head {head} (lag {pending})", cursor["detail"])
                    self.assertEqual(bool(cursor["fix"]), pending > 500)

    def test_doctor_checks_live_schema_even_if_migrations_match(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-schema-") as temp:
            db = Path(temp) / "missing-title.db"
            store = Store(str(db))
            try:
                store.execute_strict("ALTER TABLE plan_node RENAME COLUMN title TO old_title")
            finally:
                store.close()
            result = self._run_doctor(db, Path(temp) / "unused.db")
            self.assertEqual(result.returncode, 1, result.stdout)
            checks = {c["check"]: c for c in json.loads(result.stdout)["checks"]}
            self.assertEqual(checks["schema.migration_parity"]["status"], "ok")
            self.assertEqual(checks["schema.live_columns"]["status"], "error")
            self.assertIn("plan_node.title", checks["schema.live_columns"]["detail"])

    def test_doctor_does_not_treat_a_failed_cursor_query_as_an_empty_log(self) -> None:
        with tempfile.TemporaryDirectory(prefix="prebrief-cursor-") as temp:
            db = Path(temp) / "invalid-state.db"
            store = Store(str(db))
            try:
                # A fresh database may omit this table, but an existing one
                # without its cursor cannot be read as cursor zero.
                store.execute_strict("CREATE TABLE projector_state (id INTEGER PRIMARY KEY)")
            finally:
                store.close()
            result = self._run_doctor(db, Path(temp) / "unused.db")
            self.assertEqual(result.returncode, 1, result.stdout)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "error")
            checks = {c["check"]: c for c in report["checks"]}
            self.assertEqual(checks["projector.cursor"]["status"], "error")
            self.assertIn("last_event_id", checks["projector.cursor"]["detail"])
            self.assertEqual(checks["tenant.labelling"]["status"], "ok")

    def test_doctor_checks_projected_and_legacy_claims_without_exposing_subjects(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            db = Path(temp) / "claims.db"

            def check(count):
                before = db.read_bytes()
                result = self._run_doctor(db, Path(temp) / "unused.db")
                self.assertEqual(result.returncode, 1 if count else 0, result.stdout)
                checks = {c["check"]: c for c in json.loads(result.stdout)["checks"]}
                self.assertEqual(checks["memory.echo"]["status"], "error" if count else "ok")
                self.assertTrue(checks["memory.echo"]["detail"].startswith(f"{count} "))
                self.assertNotIn("fixture text", result.stdout)
                self.assertEqual(db.read_bytes(), before)

            with closing(Store(str(db))) as store:
                for subject in ("[fleet-context] fixture text", "[fleet-update] fixture text", "ordinary"):
                    assert_claim(store, "agent", "session", subject, "seen")
                self.assertEqual(project_events(store)["claim"], 3)
            check(2)
            with closing(Store(str(db))) as store:
                store.execute_strict("CREATE TABLE claims (subject TEXT, status TEXT)")
                store.execute_strict("INSERT INTO claims VALUES ('fleet-context legacy', 'active')")
                assert_claim(store, "agent", "session", "moving target", "seen")
                self.assertEqual(project_events(store)["claim"], 1)
            check(4)
            with closing(Store(str(db))) as store:
                store.execute_strict("UPDATE claim SET status='retired' WHERE subject != 'ordinary'")
                store.execute_strict("UPDATE claims SET status='retired'")
            check(0)

    def test_doctor_exception_returns_one(self) -> None:
        with mock.patch.object(cli, "cmd_doctor", side_effect=RuntimeError("doctor fault")):
            self.assertEqual(cli.main(["doctor"]), 1)

    def test_doctor_uses_installed_metadata_without_source_tree(self) -> None:
        store = Store(":memory:")
        try:
            with mock.patch("os.path.isfile", return_value=False), mock.patch(
                "importlib.metadata.version", return_value=__version__,
            ):
                checks = {check["check"]: check for check in doctor.run(store)}
            self.assertEqual(checks["release.version"]["status"], "ok")
            self.assertIn("installed distribution", checks["release.version"]["detail"])
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()

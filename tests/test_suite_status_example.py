"""The portfolio status example consumes only two aggregate reports."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from prebrief.store import Store
from prebrief.client import register
from prebrief import make_decision, project_events


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "suite_status.py"
LANES = dict(schemaVersion=1, source="lane-manager", kind="saved-lane-summary",
             total=3, fresh=2, resume=1, skipped=1)
STATS = {"last_24h": {}, "current": {"live_agents": 1}}


class SuiteStatusExample(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lanes = self.root / "lanes.json"
        self.stats = self.root / "prebrief.json"
        self.lanes.write_text(json.dumps(LANES), encoding="utf-8")
        self.stats.write_text(json.dumps(STATS), encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-B", *map(str, args)],
                              cwd=ROOT, capture_output=True, encoding="utf-8",
                              timeout=10, check=False)

    def run_example(self):
        return self.run_cli(EXAMPLE, self.lanes, self.stats)

    def test_combines_saved_and_live_counts_without_changing_either_source(self):
        source = self.root / "synthetic-source.db"
        snapshot = self.root / "synthetic-snapshot.db"
        store = Store(str(source))
        try:
            register(store, "synthetic-live-id", "synthetic-session", "builder", "synthetic task")
        finally:
            store.close()
        backup = self.run_cli("-m", "prebrief", "backup", snapshot, "--db", source)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        before = snapshot.read_bytes()
        stats = self.run_cli("-m", "prebrief", "stats", "--db", snapshot)
        self.assertEqual(stats.returncode, 0, stats.stderr)
        self.stats.write_text(stats.stdout, encoding="utf-8")
        inputs = [self.lanes.read_bytes(), self.stats.read_bytes()]

        result = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("saved restore plan: 3 total (2 start fresh, 1 attempt resume); skipped files: 1", result.stdout)
        self.assertIn("live agents when stats ran: 1", result.stdout)
        self.assertIn("Do not add or match these counts.", result.stdout)
        self.assertNotIn("synthetic-", result.stdout)
        self.assertEqual([self.lanes.read_bytes(), self.stats.read_bytes()], inputs)
        self.assertEqual(snapshot.read_bytes(), before)
        self.assertFalse(list(self.root.glob("synthetic-snapshot.db-*")))

    def test_reports_pending_decision_in_an_actual_backup(self):
        source = self.root / "synthetic-source.db"
        snapshot = self.root / "synthetic-snapshot.db"
        store = Store(str(source))
        try:
            first = make_decision(store, "synthetic-project", "session", "private-title-one", "older")
            project_events(store, upto=first)
            make_decision(store, "synthetic-project", "session", "private-title-two", "newer")
        finally:
            store.close()

        backup = self.run_cli("-m", "prebrief", "backup", snapshot, "--db", source)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        binary = snapshot.read_bytes()
        enriched = self.run_cli("-m", "prebrief", "stats", "--snapshot-info", "--db", snapshot)
        self.assertEqual(enriched.returncode, 0, enriched.stderr)
        report = json.loads(enriched.stdout)
        self.assertEqual(report["snapshot"]["pending_events"], 1)
        self.stats.write_text(enriched.stdout, encoding="utf-8")
        result = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("decision handoff: 1 standing; pending projector events: 1", result.stdout)
        self.assertIn("Standing decisions in this snapshot may be stale.", result.stdout)
        self.assertNotIn("private-title", result.stdout)
        self.assertEqual(snapshot.read_bytes(), binary)

        del report["snapshot"]
        self.stats.write_text(json.dumps(report), encoding="utf-8")
        legacy = self.run_example()
        self.assertEqual(legacy.returncode, 0, legacy.stderr)
        self.assertIn("projection status unknown", legacy.stdout)

    def test_old_backup_report_has_distinct_source_event_and_check_times(self):
        source = self.root / "synthetic-source.db"
        snapshot = self.root / "synthetic-snapshot.db"
        store = Store(str(source))
        try:
            first = make_decision(store, "fictional-author", "session", "Paper", "matte")
            project_events(store, upto=first)
            last = make_decision(store, "fictional-author", "session", "Labels", "blue")
            # Event order is independent of the stored wall-clock values.
            store.execute_strict("UPDATE events SET ts=? WHERE id=?",
                                 ("2013-01-01T00:00:00Z", first))
            store.execute_strict("UPDATE events SET ts=? WHERE id=?",
                                 ("2012-03-01T06:00:00+02:00", last))
        finally:
            store.close()

        backup = self.run_cli("-m", "prebrief", "backup", snapshot, "--db", source)
        self.assertEqual(backup.returncode, 0, backup.stderr)
        old_file_time = 1_100_000_000
        os.utime(snapshot, (old_file_time, old_file_time))
        before = snapshot.read_bytes()

        def stats(*flags):
            proc = self.run_cli("-m", "prebrief", "stats", "--db", snapshot, *flags)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        self.assertEqual(set(stats()), {"last_24h", "current"})
        previous = stats("--snapshot-info")
        self.assertEqual(set(previous["snapshot"]),
                         {"sampled_at_utc", "pending_events", "projector_cursor"})
        enriched = stats("--source-event-info")
        info = enriched["snapshot"]
        self.assertEqual(info["pending_events"], 1)
        self.assertEqual(info["projector_cursor"], first)
        self.assertEqual(info["last_recorded_event_at_utc"], "2012-03-01T04:00:00Z")
        as_of = datetime.fromisoformat(info["sampled_at_utc"][:-1] + "+00:00")
        self.assertGreater(as_of.timestamp(), old_file_time)
        self.assertLess(abs((datetime.now(timezone.utc) - as_of).total_seconds()), 120)
        self.stats.write_text(json.dumps(enriched), encoding="utf-8")
        result = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("event-log tail: 2012-03-01T04:00:00Z (stored event time)", result.stdout)
        self.assertIn(f"stats sampled: {info['sampled_at_utc']} (report time)", result.stdout)
        self.assertIn("decision handoff: 1 standing; pending projector events: 1", result.stdout)
        self.assertIn("do not establish backup age or agent liveness", result.stdout)
        for private in ("fictional-author", "Labels", "matte", "synthetic-snapshot"):
            self.assertNotIn(private, result.stdout + json.dumps(enriched))
        self.assertEqual(snapshot.read_bytes(), before)
        self.assertEqual(snapshot.stat().st_mtime, old_file_time)

    def test_source_event_time_unknown_is_never_substituted_by_sample_time(self):
        db = self.root / "fictional-empty.db"
        store = Store(str(db))
        try:
            def check(expected):
                stats = self.run_cli("-m", "prebrief", "stats", "--source-event-info",
                                     "--db", db)
                self.assertEqual(stats.returncode, 0, stats.stderr)
                result = json.loads(stats.stdout)
                self.assertEqual(result["snapshot"]["last_recorded_event_at_utc"], expected)
                self.stats.write_text(stats.stdout, encoding="utf-8")
                return self.run_example()

            self.assertIn("event-log tail time: unknown", check(None).stdout)
            eid = store.event("observation", "fictional-author", "s", {"x": "sample"})
            for value in ("not-a-date", "2999-01-01T00:00:00Z",
                          "2000-01-01T12:34:56", 9_000_000_000_000_000):
                with self.subTest(value=value):
                    store.execute_strict("UPDATE events SET ts=? WHERE id=?", (value, eid))
                    combined = check(None)
                    self.assertEqual(combined.returncode, 0, combined.stderr)
                    self.assertIn("event-log tail time: unknown", combined.stdout)
                    self.assertNotIn(str(value), combined.stdout)
            store.execute_strict("UPDATE events SET ts=? WHERE id=?",
                                 ("2000-01-01T00:00:00Z", eid))
            self.assertIn("2000-01-01T00:00:00Z", check("2000-01-01T00:00:00Z").stdout)
            store.execute_strict("UPDATE events SET ts=? WHERE id=?", (946684800, eid))
            self.assertIn("2000-01-01T00:00:00Z", check("2000-01-01T00:00:00Z").stdout)
        finally:
            store.close()

    def test_legacy_reports_keep_exact_previous_stdout(self):
        common = (
            "Lane Manager saved restore plan: 3 total (2 start fresh, 1 attempt resume); skipped files: 1.\n"
            "Prebrief live agents when stats ran: 1 (across projects in its input store).\n"
        )
        end = "Independent snapshots: saved lanes are not live agents. Do not add or match these counts.\n"
        old_no_snapshot = self.run_example()
        self.assertEqual(old_no_snapshot.returncode, 0, old_no_snapshot.stderr)
        self.assertEqual(old_no_snapshot.stdout, common + (
            "Prebrief decision handoff: projection status unknown. Use stats --snapshot-info.\n"
        ) + end)
        legacy_info = {"sampled_at_utc": "2026-12-19T08:00:00Z", "projector_cursor": 0,
                       "pending_events": 0}
        stats = dict(STATS, current={"live_agents": 1, "standing_decisions": 0},
                     snapshot=legacy_info)
        self.stats.write_text(json.dumps(stats), encoding="utf-8")
        old_enriched = self.run_example()
        self.assertEqual(old_enriched.returncode, 0, old_enriched.stderr)
        self.assertEqual(old_enriched.stdout, common + (
            "Prebrief decision handoff: 0 standing; pending projector events: 0.\n"
            "No pending events in this snapshot does not establish its freshness.\n"
        ) + end)

    def test_checked_summary_counts_saved_lanes_not_skipped_files(self):
        checks = {"unavailable": 1, "not-directory": 2, "missing": 3, "directory": 4}
        summary = dict(LANES, schemaVersion=2, total=10, fresh=9, cwdStatusCounts=checks)
        self.lanes.write_text(json.dumps(summary), encoding="utf-8")
        result = self.run_example()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("directory: 4, missing: 3, not-directory: 2, unavailable: 1", result.stdout)
        self.assertIn("Saved lanes needing directory review: 6.", result.stdout)
        self.assertIn("live agents when stats ran: 1", result.stdout)
        self.assertIn("Do not add or match these counts.", result.stdout)
        self.stats.write_text('{"synthetic-secret": true}', encoding="utf-8")
        self.assert_failure("Invalid Prebrief report.")

    def test_clean_or_empty_checks_do_not_guarantee_restore(self):
        for total in (0, 3):
            with self.subTest(total=total):
                checks = {"directory": total, "missing": 0, "not-directory": 0, "unavailable": 0}
                summary = dict(LANES, schemaVersion=2, total=total, fresh=total, resume=0, cwdStatusCounts=checks)
                self.lanes.write_text(json.dumps(summary), encoding="utf-8")
                result = self.run_example()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(f"directory: {total}, missing: 0", result.stdout)
                self.assertNotIn("review:", result.stdout)
                self.assertIn("do not guarantee availability at restore time", result.stdout)

    def test_rejects_invalid_checked_summaries_without_disclosing_input(self):
        checks = {"directory": 2, "missing": 1, "not-directory": 0, "unavailable": 0}
        summary = dict(LANES, schemaVersion=2, cwdStatusCounts=checks)
        invalid = [
            dict(summary, schemaVersion=1), dict(summary, schemaVersion=3),
            dict(summary, cwd="synthetic-secret"), dict(summary, fresh=1),
        ]
        for counts in (None, ["synthetic-secret"], {"directory": 3},
                       dict(checks, path="synthetic-secret"), dict(checks, missing="synthetic-secret"),
                       dict(checks, missing=True), dict(checks, missing=1.0),
                       dict(checks, directory=4, missing=-1), dict(checks, directory=3)):
            invalid.append(dict(summary, cwdStatusCounts=counts))
        payloads = [json.dumps(value) for value in invalid]
        payloads.append(json.dumps(summary).replace('"missing": 1', '"missing": "synthetic-secret", "missing": 1'))
        for raw in payloads:
            with self.subTest(raw=raw):
                self.lanes.write_text(raw, encoding="utf-8")
                self.assert_failure("Invalid Lane Manager report.")

    def test_zero_is_not_freshness_and_malformed_snapshot_is_not_unknown(self):
        good = {"sampled_at_utc": "2026-12-19T08:00:00Z", "projector_cursor": 1, "pending_events": 0}
        stats = dict(STATS, current={"live_agents": 1, "standing_decisions": 2})
        self.stats.write_text(json.dumps(dict(stats, snapshot=good)), encoding="utf-8")
        clean = self.run_example()
        self.assertEqual(clean.returncode, 0, clean.stderr)
        self.assertIn("decision handoff: 2 standing; pending projector events: 0", clean.stdout)
        self.assertIn("does not establish its freshness", clean.stdout)
        for invalid in (None, {"pending_events": 0}, dict(good, pending_events=False),
                        dict(good, projector_cursor=-1), dict(good, sampled_at_utc="synthetic-secret"),
                        dict(good, last_recorded_event_at_utc="synthetic-secret"),
                        dict(good, last_recorded_event_at_utc="2030-12-19T08:00:00Z")):
            with self.subTest(snapshot=invalid):
                self.stats.write_text(json.dumps(dict(stats, snapshot=invalid)), encoding="utf-8")
                self.assert_failure("Invalid Prebrief report.")

    def test_rejects_list_rows_shape_and_inconsistent_counts_without_echoing_input(self):
        for raw in (
            json.dumps({"lanes": [{"name": "synthetic-secret"}], "skipped": 0}),
            json.dumps(dict(LANES, rows=["synthetic-secret"])),
            json.dumps(dict(LANES, total=99)),
            json.dumps(dict(LANES, schemaVersion=True)),
            json.dumps(dict(LANES, schemaVersion=2)),
            json.dumps(LANES)[:-1] + ', "total":3}',
            '{"synthetic-secret"',
        ):
            with self.subTest(raw=raw):
                self.lanes.write_text(raw, encoding="utf-8")
                self.assert_failure("Invalid Lane Manager report.")

    def test_missing_or_malformed_prebrief_count_does_not_look_like_zero(self):
        for stats in ({"current": {"live_agents": 0}},
                      {"current": {}, "last_24h": {}},
                      {"current": {"live_agents": False}, "last_24h": {}},
                      {"current": {"live_agents": -1}, "last_24h": {}}):
            with self.subTest(stats=stats):
                self.stats.write_text(json.dumps(stats), encoding="utf-8")
                self.assert_failure("Invalid Prebrief report.")
        self.stats.unlink()
        self.assert_failure("Invalid Prebrief report.")

    def assert_failure(self, label):
        result = self.run_example()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn(label, result.stderr)
        self.assertNotIn("synthetic-secret", result.stderr)
        self.assertNotIn(str(self.root), result.stderr)

"""The event log must preserve complete JSON for deduplication and replay."""
import io
import json
import unittest
from contextlib import redirect_stderr

from prebrief import Store, make_decision, project_events, rebuild
from prebrief.store import MAX_EVENT_JSON_BYTES


class EventPayloadTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)

    def test_shared_long_prefix_does_not_merge_distinct_decisions(self):
        # JSON escaping alone pushes this beyond the former 4,000-char slice.
        rationale = "保" * 750

        def emit(subject):
            return make_decision(self.store, "lead", "session", subject, "CSV",
                                 rationale=rationale)

        first, second = emit("format A"), emit("format B")
        self.assertTrue(first and second)
        self.assertNotEqual(first, second)
        self.assertEqual(emit("format A"), first)
        for fold in (project_events, rebuild):
            self.assertEqual(fold(self.store)["decision"], 2)
            self.assertEqual(self.store.execute_strict(
                "SELECT subject, choice, rationale FROM decision ORDER BY id"),
                [("format A", "CSV", rationale), ("format B", "CSV", rationale)])

    def test_maximum_unicode_decision_fields_round_trip_in_the_log(self):
        text = "🌱" * 2000
        fields = dict(subject=text[:120], choice=text, rationale=text,
                      binds=text[:300], origin=text[:80])
        self.assertTrue(make_decision(self.store, "lead", "session", **fields))
        row, = self.store.execute_strict("SELECT payload FROM events")
        data = json.loads(row[0])
        for key, value in fields.items():
            self.assertEqual(data[key], value)

    def test_unencodable_or_oversized_payload_is_not_recorded(self):
        def emit(payload):
            return self.store.event("observation", "lead", "session", payload)

        exact = "x" * (MAX_EVENT_JSON_BYTES - len(json.dumps({"note": ""})))
        self.assertTrue(emit({"note": exact}))
        errors = io.StringIO()
        with redirect_stderr(errors):
            self.assertEqual(emit({"note": exact + "fixture"}), 0)
            self.assertEqual(emit({"fixture": float("nan")}), 0)
        self.assertIn("64 KiB", errors.getvalue())
        self.assertIn("cannot encode", errors.getvalue())
        self.assertNotIn("fixture", errors.getvalue())
        self.assertEqual(self.store.execute_strict("SELECT count(*) FROM events"), [(1,)])

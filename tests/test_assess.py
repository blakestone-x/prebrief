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

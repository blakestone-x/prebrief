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

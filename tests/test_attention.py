"""The fleet brief should summarize real questions even in mixed event logs."""
import tempfile
import unittest
from pathlib import Path

from prebrief import Store
from prebrief.brief import attention
from prebrief.client import traverse


class FleetAttention(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Store(str(Path(tmp.name) / "brief.db"))
        self.addCleanup(self.store.close)

    def test_non_object_and_damaged_observations_do_not_erase_neighbors(self):
        traverse(self.store, "a", "where?", [])
        for payload in (None, [], "note", 1):
            self.store.event("observation", "other", "notes", payload)
        self.store.event("observation", "bad", "notes", {})
        self.store.sql("UPDATE events SET payload='{' WHERE actor='bad'")
        traverse(self.store, "b", " where? ", [])
        self.assertEqual(attention(self.store), ["  2x :: where?"])

    def test_only_boolean_marker_and_text_question_count(self):
        for payload in ({"traversal": "false", "q": "noise"},
                        {"traversal": 1, "q": "noise"},
                        {"traversal": True, "q": None},
                        {"traversal": True, "q": ["noise"]}):
            self.store.event("observation", "other", "notes", payload)
        traverse(self.store, "a", "actual", [])
        self.assertEqual(attention(self.store, limit=1), ["  1x :: actual"])

    def test_scoped_multiline_question_occupies_one_line(self):
        traverse(self.store, "a", "how\n  to\tbuild?", [], project="alpha")
        traverse(self.store, "b", "other", [], project="beta")
        self.assertEqual(attention(self.store, project="alpha"),
                         ["  1x :: how to build?"])

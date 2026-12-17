"""The fleet brief should summarize real questions even in mixed event logs."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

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

    def test_sample_still_caps_to_the_latest_200_questions(self):
        traverse(self.store, "old", "oldest but still recent", [])
        for n in range(200):
            self.store.event("observation", "recent", "notes",
                             {"traversal": True, "q": "current question", "n": n})
        self.assertEqual(attention(self.store), ["  200x :: current question"])

    def test_attention_window_excludes_old_text_timestamps_and_future_rows(self):
        now = 1800000000  # 2027-01-15 08:00 UTC
        for label, stamp in (
            ("inclusive end", now),
            ("exclusive start", now - 86400),
            ("recent ISO", "2027-01-15T13:00:00+06:00"),
            ("old ISO", "2027-01-14T07:59:59Z"),
            ("future ISO", "2027-01-15T14:00:01+06:00"),
            ("malformed", "not a date"),
        ):
            traverse(self.store, label, label, [])
            self.store.execute_strict("UPDATE events SET ts=? WHERE actor=?", (stamp, label))
        with patch.object(time, "time", return_value=now):
            self.assertCountEqual(attention(self.store, limit=10),
                                  ["  1x :: inclusive end", "  1x :: recent ISO"])

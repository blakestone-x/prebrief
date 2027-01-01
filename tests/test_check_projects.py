"""Check real project resolution without creating a store or printing workspace identities."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class CheckProjectsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.a, self.b, self.c, self.d = [
            self.home / name for name in ("private tour", "private+tour", "privatetour", "privatebranch")
        ]
        for folder in (self.a, self.b, self.c, self.d):
            folder.mkdir()

    def cli(self, status, *args, override=""):
        env = {**os.environ, "HOME": str(self.home), "USERPROFILE": str(self.home),
               "PREBRIEF_PROJECT": override, "PREBRIEF_DB": str(self.home / "store" / "private.db")}
        result = subprocess.run(
            [sys.executable, "-B", "-S", "-m", "prebrief", "check-projects", *args],
            cwd=ROOT, env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, status, result)
        self.assertNotIn("private", (result.stdout + result.stderr).lower())
        self.assertNotIn(str(self.home), result.stdout + result.stderr)
        self.assertFalse((self.home / "store").exists())
        self.assertFalse((self.home / ".prebrief").exists())
        if status == 2:
            self.assertEqual(result.stdout, "")
            self.assertTrue(result.stderr)
            self.assertNotIn("Traceback", result.stderr)
        else:
            self.assertEqual(result.stderr, "")
        return result.stdout

    def test_normalized_collision_and_split_count_once_each(self):
        args = ("--group", self.a, self.d, "--group", self.b, "--group", self.c)
        self.assertEqual(json.loads(self.cli(1, *args, "--json")), {
            "folders": 4, "groups": 3, "labels": 2, "collisions": 1, "splits": 1,
            "environment_override": False,
        })
        self.assertIn("Collisions", self.cli(1, *args))

    def test_single_group_checks_for_splits_not_repeated_labels(self):
        self.assertEqual(json.loads(self.cli(0, "--group", self.a, self.b, "--json"))["collisions"], 0)
        self.assertEqual(json.loads(self.cli(1, "--group", self.a, self.d, "--json"))["splits"], 1)

    def test_intentional_marker_sharing_and_environment_override(self):
        for folder in (self.a, self.d):
            (folder / ".prebrief-project").write_text("private-marker\n", encoding="utf-8")
        args = ("--group", self.a, self.d, "--group", self.b, self.c)
        self.assertEqual(json.loads(self.cli(0, *args, "--json")), {
            "folders": 4, "groups": 2, "labels": 2, "collisions": 0, "splits": 0,
            "environment_override": False,
        })
        self.assertEqual(json.loads(self.cli(1, *args, "--json", override="private-env")), {
            "folders": 4, "groups": 2, "labels": 1, "collisions": 1, "splits": 0,
            "environment_override": True,
        })
        self.assertIn("PREBRIEF_PROJECT", self.cli(1, *args, override="private-env"))

    def test_invalid_folders_never_produce_a_report(self):
        file = self.home / "private-file"
        file.touch()
        for extra in ((), ("",), ("  ",), (file,), (self.home / "private-missing",),
                      (self.a,), ("--group", self.b / ".." / self.a.name)):
            with self.subTest(extra=extra):
                self.cli(2, "--group", self.a, *extra, "--json")

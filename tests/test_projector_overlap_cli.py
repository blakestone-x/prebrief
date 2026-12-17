"""Two project commands must not reapply stale events or rewind the cursor."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from prebrief import Store

ROOT = Path(__file__).resolve().parents[1]


class OverlappingProjectCLI(unittest.TestCase):
    def test_stale_scan_neither_revives_a_decision_nor_rewinds_the_cursor(self):
        self.check_overlap(["--upto", "1"], [], events=0, decisions=0, peer_decisions=2)

    def test_rescan_processes_remaining_events_after_another_projector_commits_prefix(self):
        self.check_overlap([], ["--upto", "1"], events=2, decisions=1, peer_decisions=1)

    def check_overlap(self, worker_args, peer_args, *, events, decisions, peer_decisions):
        with tempfile.TemporaryDirectory(prefix="prebrief-overlap-") as tmp:
            home = Path(tmp)
            db = home / "synthetic.db"
            with closing(Store(str(db))) as store:
                store.event("decision.make", "synthetic", "example",
                            {"subject": "fictional layout", "choice": "north"})
                store.event("decision.supersede", "synthetic", "example", {"decision_id": 1})
                store.event("claim.assert", "synthetic", "example",
                            {"subject": "fictional claim", "predicate": "example"})

            # Pause after the first worker scans its real SQLite log but
            # before it starts its first write transaction. Only that worker
            # receives the gate; the other runs against the same DB normally.
            (home / "sitecustomize.py").write_text("""
import os
import time
from pathlib import Path
from prebrief.store import Store

home = Path(os.environ["PREBRIEF_GATE"])
original = Store.transaction
def wait_before_first_transaction(self):
    marker = home / "at-transaction"
    if not marker.exists():
        marker.touch()
        until = time.monotonic() + 10
        while not (home / "resume").exists():
            if time.monotonic() >= until:
                raise TimeoutError("test did not release projector")
            time.sleep(0.01)
    return original(self)
Store.transaction = wait_before_first_transaction
""", encoding="utf-8")
            env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home),
                   "PREBRIEF_DB": str(db), "PYTHONIOENCODING": "utf-8"}
            env.pop("PYTHONPATH", None)
            gated = {**env, "PYTHONPATH": os.pathsep.join((str(home), str(ROOT))),
                     "PREBRIEF_GATE": str(home)}
            cmd = [sys.executable, "-m", "prebrief", "project", "--db", str(db)]
            with subprocess.Popen([*cmd, *worker_args], env=gated, cwd=ROOT,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8") as worker:
                try:
                    until = time.monotonic() + 10
                    while not (home / "at-transaction").exists():
                        if worker.poll() is not None or time.monotonic() >= until:
                            self.fail("first CLI never reached its write transaction")
                        time.sleep(0.01)
                    second = subprocess.run([*cmd, *peer_args], env=env, cwd=ROOT, capture_output=True,
                                            encoding="utf-8", timeout=10)
                    self.assertEqual(second.returncode, 0, second.stderr)
                    self.assertIn(f"decision={peer_decisions}", second.stdout)
                    (home / "resume").touch()
                    out, err = worker.communicate(timeout=10)
                    self.assertEqual(worker.returncode, 0, err)
                finally:
                    if worker.poll() is None:
                        worker.kill()
                        worker.communicate()

            with closing(Store(str(db), read_only=True)) as store:
                self.assertEqual(store.execute_strict("SELECT status FROM decision WHERE id=1"),
                                 [("superseded",)])
                self.assertEqual(store.execute_strict("SELECT subject FROM claim"),
                                 [("fictional claim",)])
                self.assertEqual(store.execute_strict("SELECT last_event_id FROM projector_state"),
                                 [(3,)])
            self.assertIn(f"events={events}", out)
            self.assertIn(f"decision={decisions}", out)
            self.assertIn("last_event_id=3", out)

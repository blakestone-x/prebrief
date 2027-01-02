"""Real Prebrief previews; fictional tasks, file opens and test outcomes."""

import sys
import time
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from prebrief import Store, compose
from prebrief.inject import BUDGET


def _pair(task, target, hint, baseline, hinted):
    row = {"id": task, "targets": [target], "budget": BUDGET}
    with closing(Store(":memory:", log_open_errors=False)) as store:
        # A frequent but unrelated file appears in both risk surfaces.
        for i in range(12):
            store.execute_strict(
                "INSERT INTO tool_events (tool, path, is_error, ts) VALUES ('Read', 'docs/style.md', ?, ?)",
                (int(i == 0), time.time()),
            )
        store.execute_strict("INSERT INTO decision (subject, choice) VALUES (?, ?)", (task, "Keep existing API."))
        for name, (opens, accepted) in (("baseline", baseline), ("hinted", hinted)):
            if name == "hinted":
                store.execute_strict("UPDATE decision SET choice = choice || ?", (f" File: `{hint}`.",))
            brief = compose(store, "demo", "session", task=task, preview=True, strict_preview=True)
            row[name] = {"brief": brief, "opens": opens, "accepted": accepted}
    return row


def demo_rows() -> list:
    """Script each acceptance independently of whether the target was opened."""
    return [
        # Repeated opens count. Finding the right file sooner didn't fix the test.
        _pair("round fares", "src/fares.py", "src/fares.py",
              (["README.md", "docs/style.md", "README.md", "src/fares.py"], False),
              (["src/fares.py", "tests/fares.py"], False)),
        # The old path delays the target until the fourth open.
        _pair("expire tickets", "src/expiry.py", "legacy/expiry.py",
              (["src/expiry.py", "tests/expiry.py"], True),
              (["legacy/expiry.py", "legacy/dates.py", "README.md", "src/expiry.py"], False)),
        # No test result was recorded for the hinted attempt.
        _pair("print receipts", "src/receipt.py", "src/receipt.py",
              (["docs/style.md", "src/print.py", "src/layout.py"], False),
              (["docs/style.md", "src/receipt.py"], None)),
    ]

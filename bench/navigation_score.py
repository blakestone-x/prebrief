"""Score paired navigation traces without reading a checkout or emitting trace text."""

import re

_COMPONENT = re.compile(r"[A-Za-z0-9_.+@-]+")
_INLINE = re.compile(r"(?<!`)`([^`\r\n]+)`(?!`)")


def _paths(values: object) -> list[str]:
    if not isinstance(values, list):
        raise ValueError("expected a list of repository paths")
    for path in values:
        if not isinstance(path, str) or any(
            part in (".", "..") or not _COMPONENT.fullmatch(part) for part in path.split("/")
        ):
            raise ValueError("expected a simple repository-relative path")
    return values


def _arm(arm: dict, targets: set[str], budget: int) -> dict:
    if not isinstance(arm, dict) or arm.keys() != {"brief", "opens", "accepted"}:
        raise ValueError("invalid navigation arm")
    brief = arm["brief"]
    if not isinstance(brief, str) or not brief.strip() or len(brief) > budget:
        raise ValueError("expected a nonblank brief within budget")
    accepted = arm["accepted"]
    if accepted is not None and type(accepted) is not bool:
        raise ValueError("expected boolean or null acceptance")
    opens = _paths(arm["opens"])
    return {
        "surfaced": any(match[1] in targets for match in _INLINE.finditer(brief)),
        "opened": any(path in targets for path in opens[:3]),
        "accepted": accepted,
    }


def score(rows: list) -> dict:
    """Count positives and changes only on tasks with both observations for that metric."""
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected at least one navigation task")
    seen = set()
    metrics = {
        name: dict.fromkeys(("baseline", "hinted", "gained", "lost", "paired", "unknown"), 0)
        for name in ("surfaced", "opened", "accepted")
    }
    acceptance = {"passed": 0, "failed": 0, "unknown": 0}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "targets", "budget", "baseline", "hinted"}:
            raise ValueError("invalid navigation task")
        key, budget = row["id"], row["budget"]
        if not isinstance(key, str) or not key.isprintable() or not key.strip() or key in seen:
            raise ValueError("expected a distinct nonblank task ID")
        seen.add(key)
        if type(budget) is not int or budget <= 0:
            raise ValueError("expected a positive character budget")
        targets = set(_paths(row["targets"]))
        if not targets or len(targets) != len(row["targets"]):
            raise ValueError("expected distinct nonempty targets")

        baseline = _arm(row["baseline"], targets, budget)
        hinted = _arm(row["hinted"], targets, budget)
        for name, counts in metrics.items():
            left, right = baseline[name], hinted[name]
            if left is None or right is None:
                counts["unknown"] += 1
                continue
            counts["paired"] += 1
            counts["baseline"] += left
            counts["hinted"] += right
            counts["gained"] += right and not left
            counts["lost"] += left and not right
        if hinted["opened"] and not baseline["opened"]:
            outcome = {True: "passed", False: "failed", None: "unknown"}[hinted["accepted"]]
            acceptance[outcome] += 1

    return {
        "schema": "prebrief-navigation/v1",
        "tasks": len(rows),
        "metrics": metrics,
        "opened_gain_acceptance": acceptance,
    }

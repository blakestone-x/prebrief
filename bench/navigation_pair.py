"""Join independently ordered navigation records before scoring the paired traces."""

_TEXT = {"id", "task", "checkout", "check"}
_COMMON = _TEXT | {"budget"}
_TRACE = ("brief", "opens", "accepted")


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip() and value.isprintable()


def _index(rows: object, arm: str | None, runs: set[str]) -> dict[str, dict]:
    if not isinstance(rows, list) or not rows:
        raise ValueError("expected a nonempty navigation array")
    keys = _COMMON | ({"targets"} if arm is None else {"arm", "run_id", *_TRACE})
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or row.keys() != keys:
            raise ValueError("invalid navigation record fields")
        if not all(_text(row[name]) for name in _TEXT) or row["id"] in indexed:
            raise ValueError("invalid task metadata or repeated task ID")
        if type(row["budget"]) is not int or row["budget"] <= 0:
            raise ValueError("expected a positive character budget")
        if arm is not None:
            run = row["run_id"]
            if row["arm"] != arm or not _text(run) or run in runs:
                raise ValueError("wrong arm or invalid or repeated run ID")
            runs.add(run)
        indexed[row["id"]] = row
    return indexed


def pair_rows(review: object, baseline: object, hinted: object) -> list[dict]:
    """Return review-ordered rows; score() validates targets, briefs, opens and acceptance."""
    runs: set[str] = set()
    tasks = _index(review, None, runs)
    arms = {"baseline": _index(baseline, "baseline", runs), "hinted": _index(hinted, "hinted", runs)}
    if any(records.keys() != tasks.keys() for records in arms.values()):
        raise ValueError("navigation task sets differ")

    paired = []
    for key, task in tasks.items():
        row = {"id": key, "targets": task["targets"], "budget": task["budget"]}
        for arm, records in arms.items():
            record = records[key]
            if any(record[name] != task[name] for name in _COMMON):
                raise ValueError("navigation task metadata differs")
            row[arm] = {name: record[name] for name in _TRACE}
        paired.append(row)
    return paired

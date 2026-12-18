"""Put Lane Manager's saved plan beside Prebrief's activity report, offline."""

import argparse
import json
from pathlib import Path


LANE_FIELDS = {
    "schemaVersion", "source", "kind", "total", "fresh", "resume", "skipped",
}


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def read_object(path):
    with path.open(encoding="utf-8-sig") as stream:
        report = json.load(stream, object_pairs_hook=unique_object)
    if not isinstance(report, dict):
        raise ValueError("expected a JSON object")
    return report


def count(value):
    # bool is an int subclass, but not a count.
    if type(value) is not int or value < 0:
        raise ValueError("expected a non-negative count")
    return value


def saved_counts(path):
    report = read_object(path)
    if (set(report) != LANE_FIELDS or count(report["schemaVersion"]) != 1
            or report["source"] != "lane-manager"
            or report["kind"] != "saved-lane-summary"):
        raise ValueError("expected aggregate-only saved lane summary version 1")
    total, fresh, resume, skipped = (
        count(report[key]) for key in ("total", "fresh", "resume", "skipped")
    )
    if total != fresh + resume:
        raise ValueError("inconsistent saved lane totals")
    return total, fresh, resume, skipped


def live_count(path):
    report = read_object(path)
    if not isinstance(report.get("last_24h"), dict) or not isinstance(report.get("current"), dict):
        raise ValueError("expected a Prebrief stats report")
    return count(report["current"].get("live_agents"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane_summary", type=Path, help="JSON from lm --list --summary --json")
    parser.add_argument("prebrief_stats", type=Path, help="JSON from prebrief stats")
    args = parser.parse_args()
    # Read both reports before printing anything. Don't echo input or parser snippets.
    try:
        total, fresh, resume, skipped = saved_counts(args.lane_summary)
    except (OSError, ValueError, RecursionError):
        parser.exit(1, "Invalid Lane Manager report. Use lm --list --summary --json.\n")
    try:
        live = live_count(args.prebrief_stats)
    except (OSError, ValueError, RecursionError):
        parser.exit(1, "Invalid Prebrief report. Use prebrief stats.\n")
    print(f"Lane Manager saved restore plan: {total} total "
          f"({fresh} start fresh, {resume} attempt resume); skipped files: {skipped}.")
    print(f"Prebrief live agents when stats ran: {live} (across projects in its input store).")
    print("Independent snapshots: saved lanes are not live agents. Do not add or match these counts.")


if __name__ == "__main__":
    main()

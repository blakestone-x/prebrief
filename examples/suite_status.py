"""Put Lane Manager's saved plan beside Prebrief's activity report, offline."""

import argparse
from datetime import datetime
import json
from pathlib import Path


CWD_STATUSES = ("directory", "missing", "not-directory", "unavailable")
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
    version = count(report.get("schemaVersion"))
    fields = LANE_FIELDS if version == 1 else LANE_FIELDS | {"cwdStatusCounts"}
    if (version not in (1, 2) or set(report) != fields
            or report["source"] != "lane-manager"
            or report["kind"] != "saved-lane-summary"):
        raise ValueError("expected aggregate-only saved lane summary version 1 or 2")
    total, fresh, resume, skipped = (
        count(report[key]) for key in ("total", "fresh", "resume", "skipped")
    )
    if total != fresh + resume:
        raise ValueError("inconsistent saved lane totals")
    checks = None
    if version == 2:
        checks = report["cwdStatusCounts"]
        if not isinstance(checks, dict) or set(checks) != set(CWD_STATUSES):
            raise ValueError("expected working directory counts")
        if sum(count(checks[key]) for key in CWD_STATUSES) != total:
            raise ValueError("inconsistent working directory totals")
    return total, fresh, resume, skipped, checks


def utc_time(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("expected an ISO UTC snapshot time")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    if parsed.isoformat() != value[:-1] + "+00:00":
        raise ValueError("expected an ISO UTC snapshot time")
    return parsed


def prebrief_counts(path):
    report = read_object(path)
    if not isinstance(report.get("last_24h"), dict) or not isinstance(report.get("current"), dict):
        raise ValueError("expected a Prebrief stats report")
    live = count(report["current"].get("live_agents"))
    if "snapshot" not in report:
        return live, None
    snapshot = report["snapshot"]
    if not isinstance(snapshot, dict):
        raise ValueError("expected Prebrief snapshot information")
    sampled_at = snapshot.get("sampled_at_utc")
    parsed_sample = utc_time(sampled_at)
    source = None
    if "last_recorded_event_at_utc" in snapshot:
        tail = snapshot["last_recorded_event_at_utc"]
        if tail is not None and utc_time(tail) > parsed_sample:
            raise ValueError("source event time is later than the sample time")
        source = (sampled_at, tail)
    count(snapshot.get("projector_cursor"))
    standing = count(report["current"].get("standing_decisions"))
    return live, (standing, count(snapshot.get("pending_events")), source)



def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane_summary", type=Path, help="JSON from lm --list --summary --json [--check-cwd]")
    parser.add_argument("prebrief_stats", type=Path, help="JSON from prebrief stats")
    args = parser.parse_args()
    # Read both reports before printing anything. Don't echo input or parser snippets.
    try:
        total, fresh, resume, skipped, checks = saved_counts(args.lane_summary)
    except (OSError, ValueError, RecursionError):
        parser.exit(1, "Invalid Lane Manager report. Use lm --list --summary --json.\n")
    try:
        live, decision_handoff = prebrief_counts(args.prebrief_stats)
    except (OSError, ValueError, RecursionError):
        parser.exit(1, "Invalid Prebrief report. Use prebrief stats.\n")
    print(f"Lane Manager saved restore plan: {total} total "
          f"({fresh} start fresh, {resume} attempt resume); skipped files: {skipped}.")
    if checks is not None:
        breakdown = ", ".join(f"{key}: {checks[key]}" for key in CWD_STATUSES)
        print(f"Lane Manager working directory checks: {breakdown}.")
        if checks["directory"] != total:
            print(f"Saved lanes needing directory review: {total - checks['directory']}.")
        print("These checks do not guarantee availability at restore time.")
    print(f"Prebrief live agents when stats ran: {live} (across projects in its input store).")
    if decision_handoff is None:
        print("Prebrief decision handoff: projection status unknown. Use stats --snapshot-info.")
    else:
        standing, pending, source = decision_handoff
        print(f"Prebrief decision handoff: {standing} standing; pending projector events: {pending}.")
        if pending:
            print("Standing decisions in this snapshot may be stale.")
        else:
            print("No pending events in this snapshot does not establish its freshness.")
        if source is not None:
            sampled_at, tail = source
            if tail is None:
                print("Prebrief source event-log tail time: unknown.")
            else:
                print(f"Prebrief source event-log tail: {tail} (stored event time).")
            print(f"Prebrief stats sampled: {sampled_at} (report time).")
            print("Event time and report time do not establish backup age or agent liveness.")
    print("Independent snapshots: saved lanes are not live agents. Do not add or match these counts.")


if __name__ == "__main__":
    main()

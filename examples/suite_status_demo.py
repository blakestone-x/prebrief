"""Run the real suite-status pipeline with isolated fictional data."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
TAIL = "2012-03-01T04:00:00Z"


class DemoError(RuntimeError):
    """An expected compatibility failure with a fixed, safe diagnostic."""


def require(condition, message):
    if not condition:
        raise DemoError(message)


def demo(node, lane_cli, home, *, check_cwd=False):
    # Both producers run against temporary fixtures, not the caller's home,
    # Prebrief database or Node/Python startup options. Keep necessary OS paths.
    env = {key: os.environ[key] for key in (
        "PATH", "SystemRoot", "WINDIR", "PATHEXT", "TMP", "TEMP",
    ) if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONNOUSERSITE="1",
               PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8")

    def run(stage, *command, status=0):
        result = subprocess.run(
            command, cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=15,
        )
        require(result.returncode == status, f"{stage} returned unexpected status {result.returncode}")
        return result

    lanes = home / ".lane-manager" / "lanes"
    lanes.mkdir(parents=True)
    for label, established in (("fictional-fresh", False), ("fictional-resume", True)):
        cwd = home / "fictional-missing" if check_cwd and established else home
        (lanes / f"{label}.json").write_text(json.dumps({
            "config": {"id": label, "name": label, "cwd": str(cwd), "sessionId": "fixture-session"},
            "sessionEstablished": established,
        }), encoding="utf-8")
    (lanes / "invalid.json").write_text("not a lane save", encoding="utf-8")
    before_lanes = {path.name: path.read_bytes() for path in lanes.iterdir()}
    command = (node, str(lane_cli), "--list")
    options = ("--check-cwd",) if check_cwd else ()
    summary = run("Lane Manager aggregate", *command, "--summary", "--json", *options,
                  status=1 if check_cwd else 0).stdout
    if check_cwd:
        # Exit 1 alone could also mean a failed inventory. Require the checked report.
        checked = json.loads(summary)
        expected = {"directory": 1, "missing": 1, "not-directory": 0, "unavailable": 0}
        require(isinstance(checked, dict) and checked.get("schemaVersion") == 2
                and checked.get("cwdStatusCounts") == expected, "unexpected working directory counts")
    detail = run("Lane Manager details", *command, "--details", "--json").stdout
    detail_report = json.loads(detail)
    require(isinstance(detail_report, dict) and detail_report.get("lanes"),
            "detailed producer did not return lane rows")
    require({path.name: path.read_bytes() for path in lanes.iterdir()} == before_lanes,
            "Lane Manager inventory changed fixture saves")

    # Use Prebrief's real event writer, then its public CLI to project one
    # decision and take a portable backup that still has one event pending.
    from prebrief import Store, make_decision
    source, backup = home / "fixture-source.db", home / "fixture-backup.db"
    with closing(Store(str(source))) as store:
        first = make_decision(store, "fictional-reviewer", "fixture-session", "Fictional paper", "matte")
        tail = make_decision(store, "fictional-reviewer", "fixture-session", "Fictional labels", "blue")
        require(first and tail and first < tail, "could not seed distinct Prebrief events")
        store.execute_strict("UPDATE events SET ts=? WHERE id=?", (TAIL, tail))

    cli = (sys.executable, "-m", "prebrief")
    run("Prebrief projection", *cli, "project", "--db", str(source), "--upto", str(first))
    run("Prebrief backup", *cli, "backup", str(backup), "--db", str(source))
    before_backup = backup.read_bytes()
    stats = run("Prebrief stats", *cli, "stats", "--source-event-info", "--db", str(backup)).stdout
    summary_path, detail_path, stats_path = (home / name for name in (
        "lane-summary.json", "lane-details.json", "prebrief-stats.json",
    ))
    for path, text in ((summary_path, summary), (detail_path, detail), (stats_path, stats)):
        path.write_text(text, encoding="utf-8")

    reader = (sys.executable, str(ROOT / "examples" / "suite_status.py"))
    report = run("combined handoff", *reader, str(summary_path), str(stats_path)).stdout
    require(all(line in report for line in (
        "2 total (1 start fresh, 1 attempt resume); skipped files: 1.",
        "live agents when stats ran: 0",
        "1 standing; pending projector events: 1.",
        f"{TAIL} (stored event time)",
        "do not establish backup age or agent liveness",
    )), "unexpected combined handoff counts or source labels")
    if check_cwd:
        require("Saved lanes needing directory review: 1." in report, "reader missed the working directory warning")
    refusal = run("detailed input refusal", *reader, str(detail_path), str(stats_path), status=1)
    require(not refusal.stdout and "Invalid Lane Manager report" in refusal.stderr,
            "reader accepted a detailed inventory")
    for marker in ("fictional-fresh", "fictional-resume", "fictional-reviewer", "Fictional labels", str(home)):
        require(marker not in report + refusal.stderr, "handoff exposed fixture details")
    require(backup.read_bytes() == before_backup and not list(home.glob("fixture-backup.db-*")),
            "readback changed the standalone backup")
    if check_cwd:
        print("Lane Manager exited 1 as expected; validated the version 2 summary.")
    print(report, end="")
    print("Compatibility check: detailed inventory rejected; fixture inputs unchanged.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lane_cli", type=Path, help="trusted local Lane Manager build's dist/index.js")
    parser.add_argument("--check-cwd", action="store_true",
                        help="also check one existing and one missing fictional working directory")
    args = parser.parse_args()
    node = shutil.which("node")
    if node is None or not args.lane_cli.is_file():
        parser.error("provide a trusted built Lane Manager CLI and put Node.js on PATH")
    sys.path.insert(0, str(ROOT))
    try:
        with TemporaryDirectory(prefix="prebrief-suite-") as directory:
            demo(node, args.lane_cli.resolve(), Path(directory).resolve(), check_cwd=args.check_cwd)
    except DemoError as error:
        print(f"Suite compatibility check failed: {error}.", file=sys.stderr)
        return 1
    except (ValueError, OSError, subprocess.TimeoutExpired):
        print("Suite compatibility check failed; check both builds and CLI versions.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

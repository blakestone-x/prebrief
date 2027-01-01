"""cli — the `prebrief` command.

Subcommands:
  init    [--db PATH]                      create/open the store, print its path
  backup  <destination> [--db PATH]        snapshot all projects without overwriting
  enroll  <project_dir> [--remove]         additively wire the hook into
                                           .claude/settings.json (idempotent,
                                           never clobbers, backup kept)
  check-projects --group PATH ... [--json] check intended project groups without a store
  brief   [--db PATH] [--project NAME]     inspect an existing fleet store
  decision-evidence ID --db PATH --project NAME   inspect one standing decision
  payload <agent> <session> [--preview]    print or preview the injection
  stats   [--db PATH] [--snapshot-info]    offline fleet counts as JSON
  assess                                   24h stats + optional local-model
                                           verdict -> report + observation event
  project [--db PATH] [--upto ID]          fold pending events into projections
  rebuild [--db PATH]                      wipe projections, replay the whole
                                           log (proves they are derived)

Stdlib only. Capture-oriented commands fail open with a stderr note.
Explicit setup, inspection, replay and payload commands return nonzero on
command errors; this does not change the separate fail-open capture hook.
"""
import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

HOOK_EVENTS = {"SessionStart": 20, "UserPromptSubmit": 20,
               "PostToolUse": 15, "Stop": 15}
# Current enrollment quotes sys.executable; older versions used bare python.
# Recognize moved installations too, but not e.g. notprebrief/hook.py or
# commands which merely mention the script in a longer invocation.
HOOK_COMMAND = re.compile(r'(?:python|"[^"]+") "[^"]*[/\\]prebrief[/\\]hook\.py"')


def _db_path(override=None):
    """Resolve the store path: --db, env PREBRIEF_DB, or ~/.prebrief/prebrief.db."""
    p = override or os.environ.get("PREBRIEF_DB") or os.path.join(
        os.path.expanduser("~"), ".prebrief", "prebrief.db")
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    return p


def _store(db=None):
    from prebrief.store import Store
    return Store(_db_path(db))


def _hook_command():
    """The command line enrolled into settings.json for this installation."""
    hook = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook.py")
    return f'"{sys.executable}" "{hook}"'


def _is_ours(hook):
    return (hook.get("type") == "command"
            and HOOK_COMMAND.fullmatch(hook.get("command", "")) is not None)


# ---------------------------------------------------------------- subcommands

def cmd_check_projects(args):
    from prebrief.project_check import check_groups

    report = check_groups(args.group)
    mismatch = bool(report["collisions"] or report["splits"])
    if args.json:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"Folders: {report['folders']}; groups: {report['groups']}; labels: {report['labels']}.")
        print(f"Collisions (labels shared across groups): {report['collisions']}; "
              f"splits (groups with multiple labels): {report['splits']}.")
        if report["environment_override"]:
            print("PREBRIEF_PROJECT override active. Unset it to check folder-derived labels.")
        if mismatch:
            print("Use one distinct .prebrief-project label per group, then check again.")
        else:
            print("Project labels match the intended groups.")
    return int(mismatch)


def cmd_init(args):
    from prebrief.store import missing_columns

    if args.db == "":
        raise ValueError("empty database path")
    store = _store(args.db)
    try:
        # Store deliberately fails open for capture. Setup scripts need a
        # real failure if opening or migrating the database did not work.
        missing = missing_columns(store)
        if missing:
            raise RuntimeError("missing columns: " + ", ".join(missing) + "; run prebrief doctor")
        print(f"prebrief store ready: {store.path}")
    finally:
        store.close()


def cmd_backup(args):
    """Take a consistent snapshot, including committed pages still in the WAL."""
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from prebrief.store import default_db_path

    # Do not use Store here: a typo must not initialize an empty source,
    # and taking a backup before an upgrade must not migrate the original.
    source = Path(default_db_path() if args.db is None else args.db).resolve(strict=True)
    dest = Path(args.destination)
    sidecars = ("-wal", "-shm", "-journal")
    if dest.name.lower().endswith(sidecars):
        raise ValueError("choose a database filename, not a SQLite sidecar")
    for suffix in ("", *sidecars):
        if os.path.lexists(str(dest) + suffix):
            raise FileExistsError(f"refusing to overwrite {dest}{suffix}")

    # Build and check the copy privately on the destination filesystem.
    # Link only a completed file; even concurrent backups cannot clobber it.
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        snapshot = Path(tmp) / "snapshot.db"
        with closing(sqlite3.connect(snapshot)) as dst:
            with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src:
                src.execute("BEGIN")
                src.execute("SELECT id, kind, payload FROM events LIMIT 0")
                src.execute("SELECT agent_id, item_ref FROM delivery LIMIT 0")
                src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")
            if dst.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise ValueError("snapshot failed SQLite quick_check")
        snapshot.chmod(0o600)
        os.link(snapshot, dest)
    print(f"prebrief backup ready (all projects): {dest}")


def _settings_object(pairs):
    """Reject duplicate keys at any depth before rewriting settings.json."""
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate key {key!r} in .claude/settings.json; "
                             "merge the entries before retrying")
        obj[key] = value
    return obj


def cmd_enroll(args):
    """Additively merge our hook into <project_dir>/.claude/settings.json.

    Ported from harness enroll.py: existing hooks are preserved, our hook is
    appended as one extra matcher group per event, running twice is a no-op,
    and a timestamped backup is kept beside settings.json before any write.
    """
    # An empty shell variable must not silently select the working directory.
    if not args.project_dir or not os.path.isdir(args.project_dir):
        raise ValueError(f"expected an existing project directory, got {args.project_dir!r}; "
                         "use '.' for the current directory")
    proj = os.path.realpath(args.project_dir)
    d = os.path.join(proj, ".claude")
    p = os.path.join(d, "settings.json")
    cfg = {}
    existing = os.path.exists(p)
    if existing:
        with open(p, encoding="utf-8") as f:
            cfg = json.load(f, object_pairs_hook=_settings_object)
    hooks = cfg.setdefault("hooks", {})
    cmd = _hook_command()
    changed = False
    for ev, tmo in HOOK_EVENTS.items():
        if args.remove:
            if ev not in hooks:
                continue
            kept = []
            for group in hooks[ev]:
                entries = group.get("hooks", [])
                remaining = [h for h in entries if not _is_ours(h)]
                if len(remaining) == len(entries):
                    kept.append(group)
                else:
                    changed = True
                    if remaining:
                        kept.append({**group, "hooks": remaining})
            hooks[ev] = kept
            continue
        groups = hooks.setdefault(ev, [])
        if not any(_is_ours(h) for g in groups for h in g.get("hooks", [])):
            groups.append({"hooks": [{"type": "command", "command": cmd,
                                      "timeout": tmo}]})
            changed = True
    if changed:
        if not os.path.isdir(d):
            os.mkdir(d)  # Only create .claude, never a project tree.
        if existing:
            # Never replace the original backup on rapid enroll/remove cycles.
            prefix = "settings.json.pre-prebrief-" + time.strftime("%Y%m%d%H%M%S-")
            with tempfile.NamedTemporaryFile(dir=d, prefix=prefix, suffix=".bak",
                                             delete=False) as backup:
                with open(p, "rb") as source:
                    shutil.copyfileobj(source, backup)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    print(f"{'removed from' if args.remove else 'enrolled'} {proj} "
          f"(changed={changed}; backup={changed and existing})")


def cmd_doctor(args):
    """Self-diagnostics against the live database. Exit 1 on any ERROR."""
    from prebrief import doctor
    from prebrief.store import Store
    # _store() creates parent directories, even for a mistyped path.
    store = Store(args.db, read_only=True)
    try:
        text, code = doctor.report(store, as_json=args.json)
    finally:
        store.close()
    print(text)
    return code


def _project_argument(value):
    if not value.strip():
        raise argparse.ArgumentTypeError("project label cannot be blank")
    return value


def cmd_brief(args):
    from prebrief import brief
    # No --project = the operator view (every tenant). Agents never get this
    # path; they go through inject.compose, which is always project-scoped.
    from prebrief.store import Store, missing_columns
    store = Store(args.db, read_only=True)
    try:
        if missing_columns(store):
            raise RuntimeError("incomplete store schema; run prebrief doctor")
        # Progress and rendered rows are read within one SQLite snapshot.
        try:
            _, pending = _projection_progress(store, args.project)
        except Exception:
            progress = "Projection freshness unavailable; projected rows can be stale. Run prebrief doctor."
        else:
            scope = " in this project" if args.project is not None else ""
            if pending:
                noun = "event" if pending == 1 else "events"
                progress = f"Projection lag: {pending} {noun} pending{scope}; projected rows can be stale."
            else:
                progress = f"No events pending projection{scope}."
        if args.project is not None:
            progress += " Shared projections may lag events from other projects."
        progress += " Watermark describes the event log, not projection progress."
        text, wm = brief.full_brief(store, project=args.project, strict=True,
                                    projection_note=progress)
    finally:
        store.close()
    print(text)
    print(f"(watermark {wm})", file=sys.stderr)


def _evidence_decision_id(value):
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) > 2**63 - 1:
        raise argparse.ArgumentTypeError("expected a positive SQLite decision ID")
    return int(value)


def cmd_decision_evidence(args):
    """Read one visible standing decision and its projection status in one snapshot."""
    from prebrief.brief import decision_build_join
    from prebrief.store import Store, missing_columns, norm_project, scope_clause

    if args.reject_choice_cutoff and not args.include_choice:
        print("prebrief decision-evidence: --reject-choice-cutoff requires --include-choice", file=sys.stderr)
        return 1
    # No fallback to a configured store or silently shortened project.
    project = args.project.strip()
    if not args.db or project != norm_project(project):
        print("prebrief decision-evidence: explicit database and bounded project required", file=sys.stderr)
        return 1
    store = Store(args.db, read_only=True, log_open_errors=False)
    try:
        try:
            if missing_columns(store):
                raise ValueError("incomplete store")
            cursor, pending = _projection_progress(store)
            if pending:
                print("prebrief decision-evidence: projection has pending events; run prebrief project first",
                      file=sys.stderr)
                return 1
            if not cursor:
                raise ValueError("unprojected store")
            # Use the same tenant visibility and goal join as the brief, but
            # never derive discrete evidence from the rendered prose.
            visible, params = scope_clause(project, prefix="d")
            join, join_params = decision_build_join(project)
            choice = ",CASE WHEN length(CAST(d.choice AS BLOB))<=8000 THEN d.choice END" if args.include_choice else ""
            rows = store.execute_strict(
                "SELECT d.id, COALESCE(d.project,'default'), d.scope_root, g.id, g.status"
                f"{choice} FROM decision d {join} "
                f"WHERE d.id=? AND d.status='standing' AND {visible}",
                join_params + (args.decision_id,) + params,
            )
        except Exception:
            print("prebrief decision-evidence: could not read a complete projected snapshot; run prebrief doctor",
                  file=sys.stderr)
            return 1
        if not rows:
            print("prebrief decision-evidence: no visible standing decision for that ID", file=sys.stderr)
            return 1
        ident, source, scope, goal, goal_status, *rest = rows[0]
        status = goal_status if goal_status in ("open", "claimed", "blocked", "done", "abandoned") else "unknown"
        report = {
            "schema": "prebrief-decision-evidence/v1",
            "project": project,
            "decision_id": ident,
            "decision_project": source,
            "status": "standing",
            "projection": "caught_up_in_snapshot",
            "scope": (
                {"kind": "project"} if scope is None else
                {"kind": "build", "visibility": "unavailable"} if goal is None else
                {"kind": "build", "visibility": "visible", "id": goal, "status": status}
            ),
        }
        if args.include_choice:
            value = rest[0]
            # Historical decision.make projections can be prefixes at 500
            # characters. Longer direct writes lack reliable provenance too.
            if (not isinstance(value, str) or len(value) > 2000
                    or (args.reject_choice_cutoff and len(value) >= 500)):
                print("prebrief decision-evidence: recorded choice is unavailable", file=sys.stderr)
                return 1
            report["choice"] = value
    finally:
        store.close()
    print(json.dumps(report, ensure_ascii=True))
    return 0


def cmd_payload(args):
    from prebrief import inject
    from prebrief.store import Store, delivery_cursors_ahead, missing_columns
    # An unset shell variable must not consume delivery in the default store.
    if args.db == "":
        print("prebrief payload: empty database path", file=sys.stderr)
        return 1
    # Inspect one snapshot for preview. Recording may migrate a supported
    # event store, but must never create one at a typo or in an unrelated DB.
    store = Store(args.db, read_only=args.preview, require_event_payload=not args.preview)
    try:
        if args.preview:
            if missing_columns(store):
                raise RuntimeError("incomplete store schema; run prebrief doctor")
        else:
            try:
                incomplete = missing_columns(store)
            except RuntimeError:
                raise RuntimeError("recording requires an existing Prebrief event store; "
                                   "check --db or run prebrief init for a new store") from None
            if incomplete:
                raise RuntimeError("incomplete store schema; run prebrief doctor")
        if delivery_cursors_ahead(store, args.agent):
            raise RuntimeError("recipient delivery cursor is ahead of this store's event log; "
                               "use a known-good backup")
        try:
            inject.compose(store, args.agent, args.session,
                           role=args.role, task=args.task,
                           project=args.project, preview=args.preview,
                           strict_preview=args.preview,
                           emit=lambda text: print(text, flush=True),
                           strict_delivery=not args.preview)
        except inject.DeliveryRecordIncomplete as exc:
            print(f"prebrief payload: payload was emitted but {exc}; "
                  "check the database before retrying", file=sys.stderr)
            return 1
        except (OSError, UnicodeError):
            print("prebrief payload: could not write stdout; delivery was not recorded",
                  file=sys.stderr)
            return 1
    finally:
        store.close()


# ---------------------------------------------------------------- projector

def _fmt_counts(counts):
    """One-line render of a projector counts dict, in a stable key order."""
    order = ("events", "plan_node", "decision", "claim", "awareness",
             "skipped", "last_event_id")
    parts = [f"{k}={counts.get(k, 0)}" for k in order if k in counts]
    # Only worth screen space when non-zero, but never hidden when they fire:
    # a refused cross-tenant write or a dead-lettered event is a thing an
    # operator must be able to see without reading stderr.
    for k in ("cross_tenant", "dead_letter", "errors"):
        if counts.get(k):
            parts.append(f"{k}={counts[k]}")
    if counts.get("error"):
        parts.append(f"error={counts['error']}")
    return " ".join(parts)


def cmd_project(args):
    """Fold every event past the cursor into the projection tables."""
    from prebrief import projector
    from prebrief.store import Store
    store = Store(args.db, require_event_log=True)
    try:
        counts = projector.project_events(store, upto=args.upto)
    finally:
        store.close()
    failed = bool(counts.get("errors") or "error" in counts)
    print(("project failed: " if failed else "projected: ") + _fmt_counts(counts))
    return int(failed)


def cmd_rebuild(args):
    """Wipe the projections and replay the entire log from event 1.

    Rows written directly to a projection table (the deprecated client.plan /
    client.decide path) have no event behind them and do NOT survive.
    """
    from prebrief import projector
    from prebrief.store import Store
    store = Store(args.db, require_event_log=True)
    try:
        counts = projector.rebuild(store)
    finally:
        store.close()
    failed = bool(counts.get("errors") or "error" in counts)
    print(("rebuild failed: " if failed else "rebuilt: ") + _fmt_counts(counts))
    return int(failed)


# ------------------------------------------------------------------- assess

def _assess_stats(store, *, counts_only=False, now=None):
    """Last-24h activity. Never publish an empty report on a failed read."""
    from prebrief.brief import live_agent_filter
    from prebrief.store import timestamp_in_window

    query = store.execute_strict
    now = time.time() if now is None else now
    window = (now - 86400, now)
    recent = timestamp_in_window("ts")
    s = {}
    s["sessions_started"] = query(
        f"SELECT count(*) FROM events WHERE kind='session.start' AND {recent}",
        window)
    s["deliveries"] = query(
        "SELECT count(*), count(DISTINCT agent_id) FROM delivery "
        "WHERE item_ref NOT IN ('manual','wm') "
        f"AND {timestamp_in_window('delivered_at')}", window)
    # Legacy rows can be truncated. Guard JSON functions with CASE rather
    # than relying on SQL predicate order. Only client.traverse's boolean
    # marker counts; a previous assessment can mention "traversal" in prose.
    traversals = f"""
        WITH observations AS (
            SELECT CASE WHEN json_valid(payload) THEN payload END AS body
            FROM events WHERE kind='observation' AND {recent}
        ), traversals AS (
            SELECT CASE WHEN json_type(body,'$.q')='text'
                        THEN trim(json_extract(body,'$.q'), char(9,10,13,32))
                   END AS question
            FROM observations WHERE json_type(body,'$.traversal')='true'
        )
    """
    s["traversals"] = query(
        traversals + "SELECT count(*) FROM traversals", window)
    s["open_decisions"] = query(
        "SELECT count(*) FROM decision WHERE status='standing'")
    s["tool_errors"] = query(
        "SELECT coalesce(sum(is_error),0), count(*) FROM tool_events "
        f"WHERE {recent}", window)
    if not counts_only:
        s["top_asked"] = query(
            traversals + "SELECT question, count(*) FROM traversals "
            "WHERE question <> '' GROUP BY question "
            "ORDER BY count(*) DESC, question LIMIT 3", window)
    present, params = live_agent_filter(now=now)
    s["live_agents"] = query(
        f"SELECT count(*) FROM awareness WHERE {present}", params)
    return s


def _projection_progress(store, project=None):
    """Count actual pending events in this scope, without exposing peers' log positions."""
    from prebrief.projector import _cursor_in_gap, _cursor_value
    from prebrief.store import norm_project, scope_clause

    query = store.execute_strict
    head = query("SELECT COALESCE(MAX(id),0) FROM events")[0][0]
    has_state = query("SELECT 1 FROM sqlite_master WHERE type='table' AND name='projector_state'")
    cursor = _cursor_value(query(
        "SELECT last_event_id FROM projector_state WHERE id=1")) if has_state else 0
    if cursor > head or _cursor_in_gap(query, cursor, head):
        raise ValueError("projector cursor does not match the event log; run prebrief doctor")
    scope, params = scope_clause(None if project is None else norm_project(project), shared=False)
    pending = query(f"SELECT COUNT(*) FROM events WHERE id > ? AND {scope}",
                    (cursor,) + params)[0][0]
    return cursor, pending


def _stats_snapshot_info(store, now):
    """Report progress without creating state or inferring counts from ID gaps."""
    from datetime import datetime, timezone

    cursor, pending = _projection_progress(store)
    return {
        "sampled_at_utc": datetime.fromtimestamp(now, timezone.utc).isoformat().replace("+00:00", "Z"),
        "projector_cursor": cursor,
        "pending_events": pending,
    }


def _source_tail_event_time(store, now):
    """Return the tail row's recorded UTC time, not a backup or liveness time."""
    from datetime import datetime, timezone

    rows = store.execute_strict("SELECT ts FROM events ORDER BY id DESC LIMIT 1")
    if not rows:
        return None
    value = rows[0][0]
    try:
        if type(value) in (int, float):
            stamp = datetime.fromtimestamp(value, timezone.utc)
        elif isinstance(value, str):
            timestamp = value[:-1] + "+00:00" if value.endswith("Z") else value
            stamp = datetime.fromisoformat(timestamp)
            if stamp.utcoffset() is None:
                return None  # An unqualified clock value is not portable.
            stamp = stamp.astimezone(timezone.utc)
        else:
            return None
        if stamp > datetime.fromtimestamp(now, timezone.utc):
            return None
        return stamp.isoformat().replace("+00:00", "Z")
    except (OSError, OverflowError, ValueError):
        return None


def cmd_stats(args):
    """Fleet totals only; never emit question text or invoke the assessor."""
    from prebrief.store import Store, missing_columns
    store = Store(args.db, read_only=True)
    try:
        if missing_columns(store):
            raise RuntimeError("incomplete store schema; run prebrief doctor")
        now = time.time()
        day = _assess_stats(store, counts_only=True, now=now)
        # Store pins a read transaction. Metadata and counts share that snapshot.
        snapshot = (_stats_snapshot_info(store, now)
                    if args.snapshot_info or args.source_event_info else None)
        if args.source_event_info:
            snapshot["last_recorded_event_at_utc"] = _source_tail_event_time(store, now)
    finally:
        store.close()
    deliveries, recipients = day["deliveries"][0]
    errors, calls = day["tool_errors"][0]
    report = {
        "last_24h": {
            "sessions_started": day["sessions_started"][0][0],
            "deliveries": deliveries,
            "distinct_recipients": recipients,
            "traversals": day["traversals"][0][0],
            "tool_events": calls,
            "tool_errors": errors,
        },
        "current": {
            "standing_decisions": day["open_decisions"][0][0],
            "live_agents": day["live_agents"][0][0],
        },
    }
    if snapshot is not None:
        report["snapshot"] = snapshot
    print(json.dumps(report))


def _assess_local(day, url="http://127.0.0.1:11434"):
    """Local-model verdict on the day's stats; deterministic fallback."""
    prompt = ("You audit a context-injection system for agent fleets. "
              f"Yesterday's stats (sqlite rows):\n"
              f"{json.dumps(day, default=str)[:3000]}\n\n"
              'Output STRICT JSON: {"caught": ["<=2 issues visible in the '
              'stats"], "fixed_or_fine": ["<=2 things working as designed"], '
              '"improve": "<=25 words, ONE concrete change to the injected '
              'brief", "confidence": 0.0-1.0}')
    try:
        body = json.dumps({"model": "qwen3:14b", "stream": False,
                           "format": "json",
                           "messages": [{"role": "user", "content": prompt}],
                           "options": {"num_predict": 400}}).encode()
        req = urllib.request.Request(url.rstrip("/") + "/api/chat", data=body,
                                     headers={"content-type": "application/json"})
        with urllib.request.urlopen(req, timeout=180) as r:
            out = json.loads(json.load(r)["message"]["content"])
        if isinstance(out.get("caught"), list):
            out.setdefault("fixed_or_fine", [])
            out.setdefault("improve", "no change proposed")
            out.setdefault("confidence", 0.0)
            # JSON mode alone doesn't enforce the verdict shape. In
            # particular, null breaks report generation and a string in
            # place of a list would be printed one character at a time.
            findings = out["fixed_or_fine"]
            score = out["confidence"]
            if (isinstance(findings, list)
                    and all(isinstance(s, str) and s.strip()
                            for s in [*out["caught"], *findings, out["improve"]])
                    and type(score) in (int, float) and 0 <= score <= 1):
                return out, "qwen3:14b"
    except Exception:
        pass
    return {"caught": ["local assessment lane unavailable"],
            "fixed_or_fine": ["deterministic stats captured"],
            "improve": "manual review of stats below",
            "confidence": 0.0}, "fallback"


def cmd_assess(args):
    """Daily moving-target quality loop, ported from mt_assess.py.

    Pulls 24h stats from the store, gets a local-model verdict (deterministic
    fallback when Ollama is down), writes ~/.prebrief/reports/mt-assess-DATE.md,
    and records an observation event so findings surface in the moving target.
    """
    from prebrief.store import Store

    # A daily assessment should read an existing event log, not silently
    # initialize a typo or adopt an unrelated SQLite database.
    store = Store(require_event_log=True)
    try:
        _write_assessment(store, args.offline)
    finally:
        store.close()


def _write_assessment(store, offline):
    day = _assess_stats(store)
    if offline:
        model = "offline"
        verdict = {"caught": [], "improve": "review the daily stats manually"}
    else:
        verdict, model = _assess_local(day)
    date = time.strftime("%Y-%m-%d")
    lines = [f"# Moving-target assessment — {date} (assessor: {model})", ""]
    if offline:
        lines.append("Manual review requested; no model verdict.")
    else:
        lines.append(f"- caught: {'; '.join(str(c) for c in verdict['caught'])}")
        lines.append("- working: "
                     + "; ".join(str(x) for x in verdict["fixed_or_fine"]))
        lines.append(f"- improve next: {verdict['improve']} "
                     f"(conf {verdict['confidence']})")
    lines.append("\n## raw stats (24h)")
    for k, v in day.items():
        lines.append(f"- {k}: {v}")
    reports = os.path.join(os.path.expanduser("~"), ".prebrief", "reports")
    os.makedirs(reports, exist_ok=True)
    rp = os.path.join(reports, f"mt-assess-{date}.md")
    # Stage beside the destination so a failed write leaves today's prior
    # report intact. Close the file before replacing it on Windows.
    with tempfile.TemporaryDirectory(dir=reports) as tmp:
        staged = os.path.join(tmp, "report.md")
        with open(staged, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        os.replace(staged, rp)
    print(f"report -> {rp}")
    event_id = store.event("observation", "mt-assess", "daily",
                           {"mt_assess": True, "date": date,
                            "improve": str(verdict["improve"]),
                            "caught": [str(c) for c in verdict["caught"][:2]],
                            "assessor": model})
    if not event_id:
        raise RuntimeError("report saved but observation event failed")
    print(f"improve: {verdict['improve']}")


# --------------------------------------------------------------------- main

class _ProjectCheckParser(argparse.ArgumentParser):
    def error(self, message):
        # Unknown options and unexpected positional arguments may contain private paths.
        super().error("invalid check-projects arguments; see prebrief check-projects --help")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    parser = _ProjectCheckParser if argv[:1] == ["check-projects"] else argparse.ArgumentParser
    ap = parser(
        prog="prebrief",
        description="Prebrief — context orchestrator for AI agent fleets.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create/open the store")
    p.add_argument("--db", default=None, help="store path override")
    p.set_defaults(fn=cmd_init)

    p = sub.add_parser("backup", help="snapshot the whole store (all projects) to a new file")
    p.add_argument("destination", help="new snapshot path; never overwrites")
    p.add_argument("--db", help="existing source store")
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("enroll",
                       help="wire the hook into a project's .claude/settings.json")
    p.add_argument("project_dir", help="existing project directory (. for current)")
    p.add_argument("--remove", action="store_true",
                   help="remove our hook commands (others untouched)")
    p.set_defaults(fn=cmd_enroll)

    p = sub.add_parser(
        "check-projects", allow_abbrev=False,
        help="check folder grouping without opening a store",
        description="Compare labels for at least two distinct folders. No database access. "
                    "Example: --group a b --group c expects a and b together and c separate.")
    p.add_argument("--group", action="append", nargs="+", required=True, metavar="PATH",
                   help="folders intended to share a project; repeat for each separate project")
    p.add_argument("--json", action="store_true", help="print aggregate counts and override status as JSON")
    p.set_defaults(fn=cmd_check_projects)

    d = sub.add_parser("doctor", help="read-only checks against an existing store")
    d.add_argument("--db")
    d.add_argument("--json", action="store_true")
    d.set_defaults(fn=cmd_doctor)

    p = sub.add_parser("brief", help="read a fleet brief from an existing store")
    p.add_argument("--db", help="store to inspect read-only (default: configured store)")
    p.add_argument("--project", type=_project_argument, default=None,
                   help="scope to one project (default: all — operator view)")
    p.set_defaults(fn=cmd_brief)

    p = sub.add_parser("decision-evidence", help="read one standing decision as scoped JSON")
    p.add_argument("decision_id", type=_evidence_decision_id)
    p.add_argument("--db", required=True, help="explicit existing Prebrief database")
    p.add_argument("--project", required=True, type=_project_argument, help="tenant for visibility checks")
    p.add_argument("--include-choice", action="store_true", help="include the recorded choice text; keep output private")
    p.add_argument("--reject-choice-cutoff", action="store_true",
                   help="refuse stored choices of 500 characters or more (requires --include-choice)")
    p.set_defaults(fn=cmd_decision_evidence)

    p = sub.add_parser(
        "payload", help="print the composed injection payload",
        description="Requires an existing Prebrief event store; use prebrief init to set up a new one. "
                    "Check the exit status: stdout may already contain the payload "
                    "if subsequent delivery recording fails.")
    p.add_argument("agent")
    p.add_argument("session")
    p.add_argument("--db", default=None, help="existing Prebrief store path override")
    p.add_argument("--preview", action="store_true",
                   help="inspect an existing store read-only without delivery or model curation")
    p.add_argument("--role", default="builder")
    p.add_argument("--task", default="")
    p.add_argument("--project", type=_project_argument, default="default",
                   help="tenant this payload is composed for")
    p.set_defaults(fn=cmd_payload)

    p = sub.add_parser("stats", help="offline read-only fleet counts as JSON",
                       description="Last 24h and current counts across all projects. "
                                   "No model, report, or event writes.")
    p.add_argument("--db", default=None, help="existing store path override")
    p.add_argument("--snapshot-info", action="store_true",
                   help="include the UTC sample time, projection cursor and pending event count")
    p.add_argument("--source-event-info", action="store_true",
                   help="include snapshot info and the stored UTC time of its event-log tail")
    p.set_defaults(fn=cmd_stats)

    p = sub.add_parser("assess",
                       help="24h stats + verdict -> report + observation event")
    p.add_argument("--offline", action="store_true",
                   help="write the report and observation without calling Ollama")
    p.set_defaults(fn=cmd_assess)

    p = sub.add_parser("project",
                       help="fold pending events into the projection tables")
    p.add_argument("--db", default=None, help="store path override")
    p.add_argument("--upto", type=int, default=None,
                   help="stop at this event id (default: end of log)")
    p.set_defaults(fn=cmd_project)

    p = sub.add_parser(
        "rebuild",
        help="wipe projections and replay the whole log (they are derived)")
    p.add_argument("--db", default=None, help="store path override")
    p.set_defaults(fn=cmd_rebuild)

    args = ap.parse_args(argv)
    try:
        result = args.fn(args)
    except Exception as e:
        if args.cmd == "check-projects":
            print("prebrief check-projects: provide at least two distinct existing folders.", file=sys.stderr)
            return 2
        # Fail open: degrade to a stderr note, never a traceback to the caller.
        print(f"prebrief {args.cmd}: {e}", file=sys.stderr)
        return 1 if args.cmd in ("init", "enroll", "doctor", "backup", "brief", "stats", "decision-evidence",
                                 "assess", "project", "rebuild", "payload") else 0
    return int(result or 0)


if __name__ == "__main__":
    sys.exit(main())

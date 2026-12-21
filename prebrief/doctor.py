"""prebrief doctor — the system diagnoses itself.

Every defect an independent reviewer found in v0.1-v0.2 was invisible until
someone went looking: a migration that never ran, a cursor ahead of its log, a
ledger claiming deliveries that were never rendered, version metadata drifting
across three files. Each is now a check that runs in under a second.

The rule this encodes: a guard that only exists in a test protects the repo;
a guard that runs against the live database protects the fleet.

  prebrief doctor            # human-readable report, exit 1 if anything is ERROR
  prebrief doctor --json     # machine-readable, for the daily assessor
"""
import json
import time

OK, WARN, ERROR = "ok", "warn", "error"


def _check(name, status, detail, fix=""):
    return {"check": name, "status": status, "detail": detail, "fix": fix}


# Keys relied on by retry deduplication and capture/delivery upserts.
_REQUIRED_UNIQUE_KEYS = (
    ("events", ("hash",)),
    ("awareness", ("agent_id",)),
    ("delivery", ("agent_id", "item_ref")),
)


def _missing_unique_keys(store):
    query = store.execute_strict
    missing = []
    for table, columns in _REQUIRED_UNIQUE_KEYS:
        # Both UNIQUE/PRIMARY KEY constraints and separately named unique
        # indexes work. Ignore partial indexes, expression keys and supersets.
        indexes = query('SELECT name FROM pragma_index_list(?) '
                        'WHERE "unique" = 1 AND partial = 0', (table,))
        expected = sorted(columns)
        for (name,) in indexes:
            actual = [row[0] for row in query(
                "SELECT lower(name) FROM pragma_index_info(?)", (name,))]
            if None not in actual and sorted(actual) == expected:
                break
        else:
            missing.append(f"{table}({', '.join(columns)})")
    return missing


def run(store):
    """Return a list of check results. Never raises — a broken doctor is useless."""
    out = []
    if getattr(store, "_conn", "unknown") is None:
        out.append(_check(
            "store.open", ERROR,
            "database connection unavailable",
            "check the database path and permissions"))
        return out

    # 1. schema/migration parity — the class behind the used_at regression
    try:
        from .store import migration_gaps
        gaps = migration_gaps()
        out.append(_check(
            "schema.migration_parity", OK if not gaps else ERROR,
            "schema and migrations agree" if not gaps else f"unmigrated columns: {gaps}",
            "add the missing (table, column, decl) to _MIGRATIONS in store.py"))
    except Exception as e:
        out.append(_check("schema.migration_parity", WARN, f"uncheckable: {e}"))

    # Migration parity checks the code, not the actual database. Capture
    # uses fail-open reads; diagnostics must distinguish SQL errors from [].
    try:
        from .store import missing_columns
        missing = missing_columns(store)
        out.append(_check(
            "schema.live_columns", ERROR if missing else OK,
            "missing columns: " + ", ".join(missing) if missing else
            "all required store columns present",
            "back up the database and check the installed schema and migrations"
            if missing else ""))
    except Exception as e:
        out.append(_check("schema.live_columns", ERROR, f"uncheckable: {e}"))

    try:
        missing = _missing_unique_keys(store)
        out.append(_check(
            "schema.unique_keys", ERROR if missing else OK,
            "missing unique keys: " + ", ".join(missing) if missing else
            "event deduplication and agent/delivery upsert keys present",
            "back up the database and compare its schema to a working store before repairing"
            if missing else ""))
    except Exception as e:
        out.append(_check("schema.unique_keys", ERROR, f"uncheckable: {e}"))

    # 2. projector cursor sanity — must never lead the log it derives from
    try:
        head = store.execute_strict("SELECT COALESCE(MAX(id),0) FROM events")
        head = int(head[0][0]) if head else 0
        has_state = store.execute_strict("SELECT name FROM sqlite_master WHERE type='table' "
                                         "AND name='projector_state'")
        cur = 0
        from .projector import _cursor_in_gap, _cursor_value
        if has_state:
            cur = store.execute_strict("SELECT last_event_id FROM projector_state WHERE id=1")
            cur = _cursor_value(cur)
        # INSERT OR IGNORE consumes AUTOINCREMENT ids even on a dedupe hit.
        # Preserve negative lag for a cursor ahead of the log, but count
        # actual pending rows (the same indexed range the projector reads).
        lag = head - cur
        if lag > 0:
            lag = store.execute_strict(
                "SELECT COUNT(*) FROM events WHERE id > ?", (cur,))[0][0]
        detail = f"cursor {cur} / log head {head} (lag {lag})"
        if lag < 0 or _cursor_in_gap(store.execute_strict, cur, head):
            reason = "cursor ahead of log" if lag < 0 else f"missing event {cur}"
            out.append(_check(
                "projector.cursor", ERROR, f"{detail}: {reason}",
                "back up the store and verify the log against a known good copy "
                "before replaying"))
        else:
            out.append(_check(
                "projector.cursor", WARN if lag > 500 else OK, detail,
                "run `prebrief project` to catch up" if lag > 500 else ""))
    except Exception as e:
        out.append(_check("projector.cursor", ERROR, f"uncheckable: {e}"))

    # 3. ledger honesty — a delivered ref must name a row that still exists
    try:
        # Match the exact keys emitted by inject, not just a numeric prefix:
        # SQLite casts '2-extra' to 2 and clamps out-of-range integers. Keep
        # the indexed row lookups in SQLite instead of querying per delivery.
        total, unresolved = store.execute_strict("""
            WITH refs AS (
                SELECT item_ref, CAST(substr(item_ref, instr(item_ref, ':') + 1)
                                      AS INTEGER) AS target
                FROM delivery
                WHERE item_ref LIKE 'decision:%' OR item_ref LIKE 'build:%'
            )
            SELECT COUNT(*), COUNT(*) - COUNT(CASE
                WHEN item_ref = 'build:' || target
                    THEN (SELECT id FROM plan_node WHERE id = refs.target)
                WHEN item_ref = 'decision:' || target
                    THEN (SELECT id FROM decision WHERE id = refs.target)
            END)
            FROM refs
        """)[0]
        out.append(_check(
            "ledger.referents", WARN if unresolved else OK,
            f"{total} item refs, {unresolved} unresolved (malformed or missing row)",
            "check build and decision references against the projections" if unresolved else ""))
    except Exception as e:
        out.append(_check("ledger.referents", ERROR, f"uncheckable: {e}"))

    # Strict payload preview reads every ref in the recipient's ledger.
    # Mirror its nonnegative integer rule, including legacy NULL as unset;
    # attention ordinals are not event IDs, so do not compare against the log.
    try:
        total, invalid = store.execute_strict("""
            SELECT COUNT(*), COUNT(CASE WHEN watermark IS NOT NULL
                AND (typeof(watermark) != 'integer' OR watermark < 0) THEN 1 END)
            FROM delivery
        """)[0]
        out.append(_check(
            "ledger.watermarks", ERROR if invalid else OK,
            f"{invalid} invalid stored watermarks or ordinals across {total} delivery rows",
            "verify a known-good backup; invalid ledgers can block payload preview"
            if invalid else ""))
    except Exception:
        out.append(_check("ledger.watermarks", ERROR, "could not inspect stored ledger values"))

    # A well-typed event cursor can still be ahead of a restored log.
    try:
        from .store import delivery_cursors_ahead
        ahead = delivery_cursors_ahead(store)
        out.append(_check(
            "ledger.event_head", ERROR if ahead else OK,
            f"{ahead} recipient event cursors ahead of this store's event log",
            "use a known-good backup; do not reset recipient cursors automatically" if ahead else ""))
    except Exception:
        out.append(_check("ledger.event_head", ERROR, "could not compare delivery cursors with the event log"))

    # 4. delivery effectiveness — count only ref kinds the matcher handles.
    # Snapshot deliveries, such as attention, are real but have no usage matcher.
    try:
        from .inject import _USAGE_REF_KINDS
        placeholders = ",".join("?" for _ in _USAGE_REF_KINDS)
        total, eligible, matched = store.execute_strict(f"""
            WITH items AS (
                SELECT used_at, substr(item_ref,1,instr(item_ref,':')-1)
                    IN ({placeholders}) AS eligible
                FROM delivery
                WHERE item_ref NOT IN ('manual','wm')
            )
            SELECT count(*), count(CASE WHEN eligible THEN 1 END),
                count(CASE WHEN eligible AND used_at IS NOT NULL THEN 1 END)
            FROM items
        """, _USAGE_REF_KINDS)[0]
        rate = (matched / eligible) if eligible else None
        st = OK if (rate is None or rate >= 0.15) else WARN
        detail = (f"{matched}/{eligible} eligible items matched activity ({rate:.0%})"
                  if rate is not None else "no eligible deliveries")
        out.append(_check(
            "delivery.effectiveness", st,
            f"{detail}; {total - eligible} other delivered items excluded",
            "review low activity matching; the signal is heuristic, not proof of use or disuse"
            if st == WARN else ""))
    except Exception as e:
        out.append(_check("delivery.effectiveness", ERROR, f"uncheckable: {e}"))

    # 5. The projector creates claim (status asserted), but can also
    # write to a pre-existing claims table. Inspect both without creating one.
    try:
        tables = {row[0] for row in store.execute_strict(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('claim','claims')")}
        echoes = 0
        for table in ("claim", "claims"):
            if table in tables:
                echoes += store.execute_strict(
                    f"SELECT COUNT(*) FROM {table} WHERE status IN ('asserted','active') AND "
                    "(subject LIKE '[fleet-context]%' OR subject LIKE '[fleet-update]%' OR "
                    "subject LIKE 'fleet-context%' OR subject LIKE '%moving target%')")[0][0]
        out.append(_check(
            "memory.echo", OK if echoes == 0 else ERROR,
            f"{echoes} possible brief echoes in current claim subjects" if tables else
            "no claims table yet (nothing extracted)",
            "review matching claims and check the extractor's echo guard" if echoes else ""))
    except Exception as e:
        out.append(_check("memory.echo", ERROR, f"uncheckable: {e}"))

    # 6. tenant hygiene — unlabelled rows silently fall into 'default'
    try:
        r = store.execute_strict("SELECT COUNT(*) FROM events WHERE COALESCE(project,'')=''")
        unlabelled = int(r[0][0]) if r else 0
        tot = store.execute_strict("SELECT COUNT(*) FROM events")
        tot = int(tot[0][0]) if tot else 0
        out.append(_check(
            "tenant.labelling", OK if unlabelled == 0 else WARN,
            f"{unlabelled}/{tot} events with no project label",
            "callers should pass project=; unlabelled rows pool into 'default'"
            if unlabelled else ""))
    except Exception as e:
        out.append(_check("tenant.labelling", ERROR, f"uncheckable: {e}"))

    # 7. release metadata agreement
    try:
        import os
        import re
        import prebrief
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        metadata_path = os.path.join(root, "pyproject.toml")
        if os.path.isfile(metadata_path):
            with open(metadata_path, encoding="utf-8") as metadata_file:
                match = re.search(r'version\s*=\s*"([^"]+)"', metadata_file.read())
            if match is None:
                raise ValueError("version missing from pyproject.toml")
            pv = match.group(1)
            source = "pyproject"
        else:
            from importlib.metadata import version
            pv = version("prebrief")
            source = "installed distribution"
        agree = pv == prebrief.__version__
        out.append(_check(
            "release.version", OK if agree else ERROR,
            f"package {prebrief.__version__}, {source} {pv}",
            "sync pyproject.toml, __init__.py and CITATION.cff" if not agree else ""))
    except Exception as e:
        out.append(_check("release.version", WARN, f"uncheckable: {e}"))

    return out


def report(store, as_json=False):
    checks = run(store)
    worst = ERROR if any(c["status"] == ERROR for c in checks) else (
        WARN if any(c["status"] == WARN for c in checks) else OK)
    if as_json:
        return json.dumps({"status": worst, "at": time.time(), "checks": checks},
                          indent=1), (1 if worst == ERROR else 0)
    mark = {OK: "  ok  ", WARN: " warn ", ERROR: " ERROR"}
    lines = ["prebrief doctor", ""]
    for c in checks:
        lines.append(f"[{mark[c['status']]}] {c['check']:<28} {c['detail']}")
        if c["fix"] and c["status"] != OK:
            lines.append(f"{'':>10}  -> {c['fix']}")
    lines.append("")
    lines.append(f"overall: {worst}")
    return "\n".join(lines), (1 if worst == ERROR else 0)

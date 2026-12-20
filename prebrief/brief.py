"""prebrief.brief — the moving target.

A standing fleet brief, regenerated on demand from the live substrate: a
PROJECTION, derived and rebuildable, zero manual feeding. Renders to a hard
character budget, carries its own watermark + timestamp, and ends with a
traversal manual so the brief is also the map's own user manual.

full_brief(store)          -> (text, watermark)   session start / spawn
delta_brief(store, since)  -> (text, watermark)   per-turn: only what changed

R2: both take an optional `project`. When given, only that project's rows (plus
rows explicitly marked shared) are rendered, and any row from another project
carries a [from project:X] tag. project=None keeps the pre-R2 unscoped view for
operator-level callers (`prebrief brief`).
"""
from contextlib import contextmanager
import time

from .store import epoch_seconds, norm_project, scope_clause, timestamp_in_window

BUDGET_CHARS = 5200   # ~1,300 tokens hard ceiling for the full brief

# SQLite trim defaults to ASCII space; match the question renderer's str.strip.
_QUESTION_WHITESPACE = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000"
)

_SCOPED_MANUAL = """
-- HOW TO GO DEEPER (project-scoped APIs) --
  refresh this project brief ... prebrief.brief.full_brief(store, project="...")
  compose a scoped payload ..... prebrief.inject.compose(..., project="...")
  record a traversal ........... prebrief.client.traverse(..., project="...")
  use the same explicit project label as this brief; raw inspection requires project/shared predicates."""

_OPERATOR_MANUAL = """
-- HOW TO GO DEEPER (operator view; project=None is intentionally all-project) --
  inspect one project .......... prebrief.brief.full_brief(store, project="...")
  compose a scoped payload ..... prebrief.inject.compose(..., project="...")
  record a traversal ........... prebrief.client.traverse(..., project="...")
  add project/shared predicates before raw inspection."""


def _manual(project: str | None) -> str:
    return _OPERATOR_MANUAL if project is None else _SCOPED_MANUAL


def _ts(epoch=None):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(epoch))
    except Exception:
        return "?"


def _line_head(raw, n=60):
    try:
        text = " ".join(str(raw).split())
        return text if len(text) <= n else text[:n - 3] + "..."
    except Exception:
        return ""


def origin_tag(row_project, row_origin, project):
    """Provenance prefix for a row rendered into `project`'s context.

    Empty for same-project rows; for a shared row that crossed a boundary it is
    an explicit '[from project:X]' (plus the asserting agent when known), so the
    reader can never mistake another tenant's text for its own state.
    """
    try:
        rp = norm_project(row_project)
        if project is None or rp == norm_project(project):
            return ""
        tag = f"[from project:{rp}]"
        if row_origin and str(row_origin) != rp:
            tag += f"[origin:{str(row_origin)[:60]}]"
        return tag + " "
    except Exception:
        return "[from project:?] "


_HEARTBEAT = epoch_seconds("updated_at")


def live_agent_filter(project=None, *, now=None):
    """Shared definition of current presence for brief and daily assessment."""
    own, params = scope_clause(project, shared=False)
    if now is None:
        now = time.time()
    return (f"status='active' AND {_HEARTBEAT} > ? AND {_HEARTBEAT} <= ? AND {own}",
            (now - 15 * 60, now) + params)


def active_build_filter(prefix=""):
    """One definition for active goals across briefs and returning payloads."""
    qualifier = f"{prefix}." if prefix else ""
    return f"{qualifier}kind='goal' AND {qualifier}status NOT IN ('done','abandoned')"


def decision_build_join(project):
    """Look up a decision's goal using the recipient's normal visibility."""
    visible, params = scope_clause(project, prefix="g")
    return (f"LEFT JOIN plan_node g ON g.id=d.scope_root AND g.kind='goal' AND {visible}",
            params)


def decision_scope_tag(scope_root, build_id, build_status):
    if scope_root is None:
        return ""
    if build_id is None:
        return " [scope: build unavailable]"
    status = (build_status if build_status in ("done", "abandoned") else
              "active" if build_status is not None else "status unavailable")
    return f" [scope: build:{build_id} {status}]"


def _overflow(rows):
    """The last column is the scoped total before LIMIT."""
    if rows and rows[0][-1] > len(rows):
        return f"{len(rows)} of {rows[0][-1]}"
    return ""


@contextmanager
def _brief_section(label, strict):
    try:
        yield
    except Exception:
        if strict:
            # The CLI reports an actionable failure, not SQL or storage details.
            raise RuntimeError(f"could not read {label}; run prebrief doctor") from None


def _full_brief_body(store, project, *, strict=False, projection_note=None):
    """Render data, failing open for agents but not for operator reads."""
    read = store.execute_strict if strict else store.sql
    out = []
    wm = 0
    proj = None if project is None else norm_project(project)
    own, op = scope_clause(proj, shared=False)            # project only
    nscoped, nsp = scope_clause(proj, prefix="n")         # goal visibility
    cscoped, csp = scope_clause(proj, prefix="c")         # child visibility
    with _brief_section("the event watermark", strict):
        rows = read(
            f"SELECT COALESCE(MAX(id),0) FROM events WHERE {own}", op)
        wm = int(rows[0][0]) if rows else 0
    out.append(f"== FLEET BRIEF @ {_ts()} (watermark {wm}) ==")
    if proj is not None:
        out.append(f"Scope: project '{proj}' (plus rows other projects "
                   f"explicitly shared, tagged [from project:X]).")
    out.append(projection_note if projection_note is not None else
               "Freshness: rows below are live projections, not curated text; "
               "regenerate via prebrief.brief.full_brief.")

    # -- presence: who is alive and what they hold -------------------------
    with _brief_section("fleet presence", strict):
        present, params = live_agent_filter(proj)
        live = read(
            "SELECT agent_id, role, status, substr(COALESCE(task_head,''),1,60), "
            f"COUNT(*) OVER () FROM awareness WHERE {present} "
            f"ORDER BY {_HEARTBEAT} DESC, agent_id LIMIT 8", params)
        count = _overflow(live) or str(len(live))
        out.append(f"\n-- LIVE AGENTS ({count}) --")
        for r in live:
            out.append(f"  {r[0]} [{r[1]}/{r[2]}] {r[3]}")

    # -- active builds: open plan state ------------------------------------
    with _brief_section("active builds", strict):
        builds = read(
            "SELECT n.id, n.title, n.status, "
            "SUM(CASE WHEN c.status='open' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN c.status='done' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN c.status='claimed' THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN c.status='blocked' THEN 1 ELSE 0 END), "
            "COALESCE(n.project,'default'), COALESCE(n.origin,''), COUNT(*) OVER () "
            # Scope the join, not the WHERE: keep visible goals with no visible children.
            f"FROM plan_node n LEFT JOIN plan_node c ON c.root_id = n.id AND {cscoped} "
            f"WHERE {active_build_filter('n')} AND {nscoped} "
            "GROUP BY n.id, n.title, n.status ORDER BY n.id DESC LIMIT 5", csp + nsp)
        count = _overflow(builds)
        out.append(f"\n-- ACTIVE BUILDS ({count}) --" if count else "\n-- ACTIVE BUILDS --")
        for ident, title, status, opened, done, claimed, blocked, row_project, origin, _ in builds:
            tag = origin_tag(row_project, origin, proj)
            out.append(
                f'  {tag}build:{ident} "{title}" open={opened} done={done} '
                f'claimed={claimed} blocked={blocked} goal={_line_head(status, 40) or "unknown"}')

    # -- standing decisions ------------------------------------------------
    with _brief_section("standing decisions", strict):
        visible, vp = scope_clause(proj, prefix="d")
        join, jp = decision_build_join(proj)
        decs = read(
            "SELECT d.id, d.subject, substr(COALESCE(d.choice,''),1,70), "
            "COALESCE(d.project,'default'), COALESCE(d.origin,''), "
            "d.scope_root, g.id, g.status, COUNT(*) OVER () "
            f"FROM decision d {join} WHERE d.status='standing' AND {visible} "
            "ORDER BY d.id DESC LIMIT 5", jp + vp)
        if decs:
            count = _overflow(decs)
            newest = f"newest {count}" if count else "newest"
            out.append(f"-- STANDING DECISIONS ({newest}) --")
            for ident, subject, choice, row_project, origin, root, goal, status, _ in decs:
                out.append(f"  {origin_tag(row_project, origin, proj)}d{ident} "
                           f"[{subject}] {choice}{decision_scope_tag(root, goal, status)}")

    # -- risk surface: what bites people lately ----------------------------
    with _brief_section("recent tool activity", strict):
        now = time.time()
        recent = timestamp_in_window("ts")
        params = (now - 86400, now) + op
        out.append("\n-- RISK SURFACE (24h) --")
        for r in read(
                "SELECT tool, COUNT(*) n, "
                "ROUND(1.0*SUM(is_error)/COUNT(*),3) err "
                f"FROM tool_events WHERE {recent} AND {own} GROUP BY tool "
                "HAVING n >= 20 AND err > 0 ORDER BY err DESC LIMIT 3", params):
            out.append(f"  tool {r[0]}: err {r[2]} over n={r[1]}")
        for r in read(
                "SELECT path, ROUND(1.0*SUM(is_error)/COUNT(*),3) err, "
                "COUNT(*) touches FROM tool_events WHERE path IS NOT NULL "
                f"AND {recent} AND {own} "
                "GROUP BY path HAVING touches >= 10 AND err > 0 "
                "ORDER BY err DESC LIMIT 3", params):
            out.append(f"  path {str(r[0])[:70]}: err {r[1]} over {r[2]} touches")

    # -- fleet attention: what agents kept asking (24h) --------------------
    att = attention(store, project=proj, strict=strict)
    if att:
        out.append("\n-- FLEET ATTENTION (most-asked, 24h) --")
        out.extend(att)

    return "\n".join(out), wm


def _bounded_first_contact(store, project, budget, inline="", *, strict=False, projection_note=None):
    """Return fitted text, watermark, manual presence and surviving inline length."""
    body, wm = _full_brief_body(store, project, strict=strict, projection_note=projection_note)
    manual = "\n" + _manual(project)
    complete = body + manual + inline
    if len(complete) <= budget:
        return complete, wm, True, len(inline)

    # Keep the under-budget ordering unchanged. When space runs out, reserve
    # the manual first and drop whole data lines before it instead of cutting it.
    suffix = manual if len(manual) <= budget else ""
    note = "  (truncated at budget)"
    room = budget - len(suffix) - len(note)
    if room < 0:
        return suffix, wm, bool(suffix), 0
    # Keep only complete physical lines; the next newline precedes the notice.
    prefix = (body + inline)[:room].rpartition("\n")[0]
    fitted = (prefix + "\n" if prefix else "") + note + suffix
    return fitted, wm, bool(suffix), max(0, len(prefix) - len(body))


def full_brief(store, project=None, *, strict=False, projection_note=None):
    """Render the full fleet brief. Strict operator reads reject failed sections."""
    text, wm, _, _ = _bounded_first_contact(
        store, project, BUDGET_CHARS, strict=strict, projection_note=projection_note)
    return text, wm


def delta_brief(store, since, project=None):
    """Render only what changed since a watermark. Returns (text, watermark);
    ('', since) when nothing changed. Events never cross a project boundary —
    there is no shared-event concept, only shared decisions/plan nodes."""
    try:
        since = int(since)
    except Exception:
        since = 0
    proj = None if project is None else norm_project(project)
    own, op = scope_clause(proj, shared=False)
    try:
        ev = store.sql(
            "SELECT id, kind, actor, substr(COALESCE(payload,''),1,60) "
            f"FROM events WHERE id > ? AND {own} ORDER BY id LIMIT 12",
            (since,) + op)
    except Exception:
        ev = []
    if not ev:
        return "", since
    out = [f"== FLEET DELTA since {since} =="]
    for r in ev:
        # Delivery pages by whole lines. Keep each event (including its
        # labels) on one line that fits even the minimum delta budget.
        kind, actor = _line_head(r[1], 120), _line_head(r[2], 120)
        out.append(f"  e{r[0]} {kind} by {actor} :: {_line_head(r[3])}")
    new_wm = int(ev[-1][0])
    return "\n".join(out), new_wm


def attention(store, limit=4, hours=24, project=None, *, strict=False):
    """Aggregate traversal observations: what the fleet kept asking lately.
    Returns formatted lines (possibly empty). Scoped to one project when given
    — what another tenant is searching for is that tenant's business."""
    lines = []
    own, op = scope_clause(None if project is None else norm_project(project),
                           shared=False)
    read = store.execute_strict if strict else store.sql
    with _brief_section("recent traversal observations", strict):
        now = time.time()
        rows = read(
            "WITH observations AS ("
            " SELECT id, CASE WHEN json_valid(payload) THEN payload END AS body "
            f"FROM events WHERE kind='observation' AND {timestamp_in_window('ts')} AND {own}"
            ") SELECT trim(json_extract(body,'$.q'), ?) AS question FROM observations "
            "WHERE json_type(body,'$.traversal')='true' AND json_type(body,'$.q')='text' "
            "AND question <> '' ORDER BY id DESC LIMIT 200",
            (now - hours * 3600, now) + op + (_QUESTION_WHITESPACE,))
        counts = {}
        for (question,) in rows:
            counts[question] = counts.get(question, 0) + 1
        top = sorted(counts.items(), key=lambda kv: -kv[1])[:limit]
        lines = [f"  {n}x :: {_line_head(q, 90)}" for q, n in top]
    return lines

# Prebrief

**Give each agent the context it needs to join ongoing work.**

[![Tests](https://github.com/blakestone-x/prebrief/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/blakestone-x/prebrief/actions/workflows/tests.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue)](pyproject.toml)
[![MIT license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Prebrief records agent activity in SQLite and composes a brief for each
recipient: current work and standing decisions on first contact, then updates
based on what that recipient has already been sent. The delivery ledger keeps
repeated context from consuming the window.

**Local storage. No server to run. No runtime dependencies.**
The Python API works with your own harness; a Claude Code hook adapter is
included. This is an early-stage reference implementation with regression tests
and a reproducible synthetic benchmark.

[Try it](#try-it-in-a-few-minutes) · [How it works](#how-it-works) ·
[Evaluation](EVALUATION.md) · [Design paper](PAPER.md) ·
[Contributing](CONTRIBUTING.md)

## What changes for an agent

| Moment | Context |
|---|---|
| Joins ongoing work | Project brief, active builds, standing decisions, and task-matched build details |
| Continues working | Events since its watermark and eligible items it has not yet been sent |
| Catches up completely | A short `fleet unchanged` response |
| Starts a fresh context | A fresh recipient ID gets a new first-contact brief |

For example, a reviewer joining a billing export task can receive the current
plan and the decision to write UTF-8 CSV immediately. Later, a pagination
decision appears as an update. The reviewer can inspect the underlying state
instead of searching a transcript for the same facts.

## Try it in a few minutes

Requires **Git and Python 3.10+**. Install from this repository in a virtual
environment. The installation may download build tooling; the demo itself
needs no model, API key, or network connection.

```bash
git clone https://github.com/blakestone-x/prebrief.git
cd prebrief
python -m venv .venv
```

For an offline look at the CLI from the repository root, run
`python -m prebrief --help`. No install or database is needed. You can
substitute `python -m prebrief` for `prebrief` in the commands below,
including when the installed script isn't on your PATH.

To continue with the installed demo, activate the environment:

| Shell | Command |
|---|---|
| macOS / Linux | `source .venv/bin/activate` |
| Windows PowerShell | `.\.venv\Scripts\Activate.ps1` |

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe` in place
of `python` below; no execution-policy change is needed.

```bash
python -m pip install .
python -I examples/quickstart.py
```

The [demo](examples/quickstart.py) creates a temporary database, records a
plan and decisions through the event API, projects them, and prints the
first brief and subsequent updates. It checks the delivery behavior and
cleans up its database on exit. It does not enroll hooks or touch your
normal Prebrief store.

To inspect correctness and reproduce the larger synthetic benchmark:

```bash
python -m unittest discover -s tests -v
python bench/bench.py
```

The benchmark writes `bench/bench_results.json`; its latency depends on your
machine. See [what these checks establish](EVALUATION.md).

**Did the hint help find a file, or fix the task?** Run
`python -B -S bench/navigation.py --demo` from the checkout. The
[paired navigation replay](bench/navigation.md) scores those outcomes
separately using Prebrief previews of fictional data and scripted traces.

## How it works

```mermaid
flowchart LR
    A["Agent or hook"] --> B["Capture API"]
    B --> C[("SQLite event log")]
    C --> D["Projector"]
    D --> E["Current plans and decisions"]
    E --> F["Brief composer"]
    C --> F
    G[("Per-recipient delivery ledger")] --> F
    F --> H["Brief or delta"]
    F --> G
    H --> A
```

1. **Capture.** Record lifecycle events, plans, decisions, and tool telemetry.
2. **Project.** Fold logged plan and decision events into queryable state.
3. **Compose.** Select project-scoped context and fit it to a character budget.
4. **Track.** Record rendered references and event watermarks so later calls
   can send the next update.

Prefer the log-first API:

```python
from prebrief import Store, compose, make_decision, project_events

store = Store("example.db")
try:
    make_decision(
        store, "lead", "planning-session",
        subject="billing export",
        choice="Write UTF-8 CSV",
        project="billing",
    )
    project_events(store)
    print(compose(
        store, "billing:reviewer:context-1", "review-session",
        task="billing export", project="billing",
    ))
finally:
    store.close()
```

**Recipient identity matters.** The ledger is keyed by `agent_id`; changing
the `session` argument alone does not reset it. Use a unique agent ID for
each project and fresh context, and keep that ID stable while that context
continues. Composition records emission before the harness consumes the text;
the ledger is not an acknowledgment that the model read or used it.
Overlapping compositions for the same recipient can still emit duplicates, but
an older completion cannot rewind the stored event watermark.

**Live agents** are marked active and have checked in within the last
15 minutes. Epoch and legacy ISO check-ins are ranked together; invalid
and future timestamps do not count. The brief shows the eight most recent in scope and the total
when there are more. The assessment counts the full fleet at report time.
A heartbeat refreshes presence; ending a session removes it immediately.
Scoped briefs count only visible steps in each build, even when another project
shares a build but keeps some of its steps private.

**Offline counts.** Run `prebrief stats --db fleet.db` on an existing store
(or omit `--db` to use the configured store). JSON separates `last_24h`
(session starts, deliveries, distinct recipients, traversals, tool events
and errors) from `current` (live agents and standing decisions). Counts
span **all projects** and exclude question text. In both `stats` and `assess`,
deliveries count ledger items, not payloads. The first-contact and watermark
markers (`manual`, `wm`) count toward neither deliveries nor distinct
recipients. Both commands
count activity after the 24-hour cutoff through the report time, even
when epoch seconds and legacy ISO timestamps coexist. ISO timestamps
without an offset use the local time zone. Unlike `assess`, this
read-only command skips Ollama, report files and observation writes.
Missing or incomplete stores return a nonzero exit instead of zero counts.

**Daily report without a model.** Run `prebrief assess --offline` to
skip Ollama and review the stats yourself. Unlike `stats`, this still
writes the daily report (including top questions across projects) to
`~/.prebrief/reports/mt-assess-YYYY-MM-DD.md`, replacing any report for
that date, and records an observation labeled `offline`. In both modes,
`assess` requires an existing Prebrief event log. Use `prebrief init`
to create a new store explicitly. A missing or unrelated database does not
replace the daily report. `assess` exits nonzero on a stats, report, or
observation failure. If
reading stats or writing the report fails, the previous report stays
intact. If only the observation fails, the new report is still available
at the printed path.

Add `--snapshot-info` to `prebrief stats` to include a `snapshot` object
with `sampled_at_utc`, `projector_cursor` (zero before projection), and the
number of actual `pending_events` in the same SQLite read snapshot. If events
are pending, projection-backed totals such as standing decisions can lag the
log. This flag does not project events or reconstruct old counts; the sample
time is when the report ran, not when a database backup was taken. An invalid
cursor fails the enriched report rather than reporting zero pending. Default
`stats` output is unchanged.

For the source event boundary, opt in with `prebrief stats --source-event-info`.
It includes snapshot metadata and `last_recorded_event_at_utc`: the stored
timestamp of the last row in event-log order, not the greatest timestamp or
the time the projector ran. The new field includes no event ID or content.
An empty log, unusable timestamp, or timestamp later than the sample reports
`null` rather than substituting the check time. This field does not establish
backup creation time, completeness, or agent liveness. The previous
`--snapshot-info` and default report schemas do not change.

**Optional Lane Manager handoff.** [This example](examples/suite_status.py)
puts the saved restore plan beside Prebrief's live-agent count. From this
checkout, with Lane Manager's `lm` already available and a Prebrief backup
snapshot in a scratch directory, run:

```bash
lm --list --summary --json > lane-summary.json
python -m prebrief stats --source-event-info --db ./scratch/backup.db > prebrief-stats.json
python examples/suite_status.py lane-summary.json prebrief-stats.json
```

To check saved working directories without exporting paths, replace the
first command with `lm --list --summary --json --check-cwd > lane-summary.json`.
This requests version 2. Lane Manager exits 0 if every check passes, or
1 **with a summary** if any lane needs review. A failed scan can also
exit 1 without JSON. Keep that status and run the reader separately:
it exits 0 for a valid handoff even with warnings, 1 for invalid reports.
Checks count lanes, not distinct paths. Skipped files are separate.

You can also supply existing JSON reports directly. For this workflow, use a
snapshot produced by `prebrief backup`, not a live SQLite database or a
filesystem copy of one. The example reads only the JSON files and writes
nothing back. It rejects detailed lane inventories rather than reading out
names, paths, IDs, or transcript data. The two reports are sampled separately:
Lane Manager counts saves in its local inventory when exported; Prebrief
counts presence at the time `stats` ran against its input store, across that
store's projects. They can be different ages and scopes. Do not sum the
counts or assume they identify the same agents. The separate decision
handoff line shows the aggregate standing-decision count and pending
projector events. With events pending, decisions may lag this snapshot's
own event log. Zero pending doesn't tell you when the backup was made.
With source-event metadata, the example distinguishes the recorded event
time from the time the report was generated (or explicitly says the source
time is unknown). Older reports still open without the source-time lines;
without snapshot metadata, projection status is shown as unknown.

To smoke-test the actual two CLI producers and the reader on fictional data,
use your already-built, trusted Lane Manager checkout:

```bash
python examples/suite_status_demo.py /path/to/lane-manager/dist/index.js
python examples/suite_status_demo.py /path/to/lane-manager/dist/index.js --check-cwd
```

The first command checks version 1. The second expects Lane Manager to
exit 1: one fictional directory exists and one is missing. The demo exits
0 after verifying the version 2 report and the reader's warning about
one lane. Neither check proves a session can resume. To see whether
existing folders would share Prebrief history, [check their project labels](#check-project-labels).

This uses a temporary home and real Lane Manager `--list` output, a portable
Prebrief backup, and the same reader above. It checks that detailed lane
inventory is rejected and distinguishes saved restore intentions from live
presence and the report clock from recorded event time. It never restores
a lane, starts an agent, or uses your existing saved state.

**Operator briefs.** `prebrief brief --db fleet.db` reads an existing
store without writing. If a section cannot be read, the command exits
nonzero and identifies the failed section instead of printing a partial
brief that looks complete. A valid empty store still prints its brief.
Agent-facing payloads retain their best-effort behavior.

**Active builds and standing decisions.** The full brief selects the newest
five of each by ID. If more qualify, the heading shows the total in scope.
For example, `ACTIVE BUILDS (5 of 9)` means four older goals were omitted.
Active build rows count child steps by status: `open` (not yet claimed),
`done`, `claimed`, and `blocked`.
Returning payloads announce unseen active goals as `NEW BUILD`; already done
or abandoned goals are not announced as new work. Subsequent completion
events still appear in the chronological delta.
Project totals include explicitly shared rows from other projects. On a busy
fleet, the brief marks omitted lines and keeps its complete traversal guide
within the character budget. First contact remains retryable if its budget
cannot fit that guide.
Build-scoped decisions keep their own standing status and identify the
visible build as active, done, or abandoned. If the build is not visible or
not present, the receipt labels the decision build-scoped without naming
its build. A finished build does not automatically supersede its decisions.
A returning recipient that already received a foreign shared decision gets
one explicit retirement notice if its still-shared row is later superseded.
The notice does not expose the source event, reason, or no-longer-visible
decisions. A first-contact brief doesn't replay old retirements.
Active build rows show the goal's own status (`goal=...`) separately from
the counts of visible steps. A blocked goal can still have open steps.
The operator's `prebrief brief` labels pending projections from the same
read snapshot as its advice. The watermark is the event-log tail in scope,
not proof that those events have been applied. A project-scoped brief
counts only its own pending events; shared rows may still lag other
projects. If progress cannot be checked, the brief labels it unavailable.

**Scoped decision evidence for local adapters.** To inspect exactly one
standing decision without parsing the brief, pass its visible numeric
`d<ID>` as an explicit ID:

```sh
python -B -S -m prebrief decision-evidence 17 --project museum --db ./scratch/backup.db
```

The versioned `prebrief-decision-evidence/v1` JSON reports the requested
project, decision ID and source project, standing status, and visible
build scope if available. It uses the same own-or-explicitly-shared
visibility as the brief. A shared decision with a hidden build is marked
build-scoped without exposing that build's ID or state. A missing,
superseded, or out-of-scope ID returns the same nonzero result and no
JSON. This is for a local operator already allowed to read the database,
not an access-control boundary. IDs and project labels are not anonymous.

By default, no subject, choice, rationale, or binding text is included.
`--include-choice` writes the **projected** choice to stdout, not necessarily
the full original text. Keep it private. Don't pass choice text to a model
by default. Before comparing choices, reject values that reach the
projection limit:

```sh
python -B -S -m prebrief decision-evidence 17 --project museum --db ./scratch/backup.db --include-choice --reject-choice-cutoff
```

Projection keeps the first 500 characters. A final `50` at positions 500–501
becomes `5`. Exactly 500 characters could be complete or truncated, so
`--reject-choice-cutoff` requires `--include-choice` and refuses **500 or
more** with a nonzero exit and no stdout. Check the original source rather
than retrying without the guard. The same check applies to older readable
backups without rewriting them. Shorter text can still be incomplete.

The query refuses any pending projector events in the read snapshot,
even for another project, because shared decisions may be affected.
“Caught up” means the projector cursor matches the event-log tail in that
snapshot. It does not certify the projection's contents, rule out dead
letters or direct edits, or establish the age or completeness of a backup.
It does not show that a particular recipient saw the item, that the preview
budget included it, or that a later snapshot still has the same standing
decision. It does not consume a preview or delivery ledger.

**Event size.** `Store.event()` stores complete JSON up to 64 KiB after
ASCII escaping. It returns `0` and logs a warning without the payload if
encoding fails or the limit is exceeded. Check the returned event ID before
relying on a write. Rebuilding cannot recover text already truncated in
older event logs. Individual field and brief display limits still apply.

**Projection is explicit.** Call `project_events(store)` after log-first
writes, or run `prebrief project`. The hook does not automatically fold
pending plan and decision events. Deprecated `client.plan` and
`client.decide` write directly to projections and do not survive a rebuild.

## Back up a store before upgrading or rebuilding

```bash
prebrief backup before-upgrade.db --db example.db
```

Omit `--db` to use `PREBRIEF_DB` or the default store. Unlike copying just
the live `.db` file, SQLite’s backup API includes committed changes still
in the write-ahead log. The command opens the source without creating or
migrating it, checks the snapshot with SQLite `quick_check`, and publishes
it as a new, standalone file. Use an existing private directory on a local
filesystem that supports hard links. Errors, including an existing destination,
return a nonzero exit code.

**The backup contains every project**, including captured content and delivery
history. Keep it private. To test a restore, make a working copy of the snapshot
and run `prebrief doctor --db working-copy.db` on that copy, not the original
snapshot. Opening a store normally can migrate it.

`project` and `rebuild` require an existing database with an event log.
Neither creates a store at a mistyped path or initializes a missing log.
Use `prebrief init` for a new store.

`prebrief rebuild --db example.db` resets the projections and cursor in one
transaction. If the reset fails, the previous projections and cursor stay
together. Replay then commits one event at a time, **not** as part of the
reset. A reset failure or reported replay halt exits nonzero. After fixing
a replay halt, use `prebrief project --db example.db` to resume from the
last committed event. `project` also exits nonzero if it cannot read the
cursor or scan the log, or if a write halts the fold. Both `doctor` and
`project` reject negative or non-integer cursors and positive cursors that do not
name an existing event, even below the log head. A gap between event IDs
is fine; a cursor inside that gap is not. Back up the store and verify the
log against a known good copy before rebuilding: a rebuild
discards direct edits to projections and does not retain live heartbeats.
Known event types with missing, unreadable, or non-object JSON payloads
are counted as `dead_letter` and `skipped`, not treated as empty objects.
The cursor advances past them so later valid events can still be folded;
check those counts even when the command exits zero. The original log is
not changed, and incremental `project` does not remove rows an older version
already projected. Recovery requires a reviewed rebuild from a checked log,
subject to the restrictions above. Unknown event types remain ordinary
skips; this is not a full validation of every event field.
Incremental projection leaves a newer live presence row in place when it folds
a delayed session event; that older event still advances the projector cursor.
A successful run with
`events=0` means this invocation did not need to fold any events in the
requested range. If another projector advances the cursor during a run,
`project` rereads its position rather than reapplying a stale batch.

`prebrief doctor` warns when more than 500 events await projection. It
counts pending rows, not gaps in event IDs left by duplicate submissions.

## Preview the next payload

To see what a recipient would receive without consuming its first brief or
pending updates, use the same agent ID and project as the recipient:

```bash
prebrief payload billing:reviewer:context-1 review-session --project billing --task "billing export" --db scratch.db --preview
```

An explicitly blank `--project` is rejected by both `brief` and `payload`
before either reads or writes a database. Omitting the flag has the existing
meaning: all projects for the operator's `brief`, and the `default` project for
`payload`. Use `--project default` to deliberately select that project.

Use an existing store with projected data. The CLI preview opens one read-only
snapshot, including committed WAL data. A missing store or missing schema
columns cause a nonzero exit instead of creating or migrating the database.
Both preview and recording reject an unreadable recipient delivery ledger
or an invalid stored watermark before emitting a handoff. Recording does
not reset an invalid cursor or advance it by guessing. For a saved store,
`prebrief doctor --db scratch.db` reports invalid ledger watermarks
or ordinals as a count, without naming recipients or modifying the store.
Both CLI modes also refuse to emit a handoff if the recipient's event cursor
is ahead of the whole store's event log, as can happen after a mismatched
restore. Doctor counts such cursors separately. Use a known-good backup;
Prebrief does not reset cursors on its own. This is not a check for missing
events within the log. SQLite may still create WAL sidecars. `--preview` (or `compose(..., preview=True)`
in Python) leaves the delivery ledger and watermark alone. It uses the
offline deterministic fit for large updates, so a later curated payload
can differ. Without `--preview`, the CLI requires an existing database with
a compatible Prebrief event log. It does not initialize a missing or unrelated
database. To set up a new store, run `prebrief init --db path/to/store.db` first.
Recording may migrate a supported older store; the preview never migrates it.
The CLI records delivery only after writing and flushing stdout. If stdout fails, retry the same payload command.
Always check the command's exit status, even when stdout contains a payload.
If delivery recording is incomplete after output has flushed, the CLI exits
nonzero. Some ledger rows may already be saved, and a retry may repeat
content. This is not an atomic delivery or proof that another process read
or saved the payload.
First contact reports when this project's own events have not been folded
into the projections. It does not advance past those events in the delivery
ledger; a later update can still report them. This notice is not a freshness
check for other projects' shared rows.
Returning payloads report a nonempty attention summary when it changes from
the last one emitted for that recipient and project, including a return to
a previous summary as older questions expire. Unchanged summaries are not
repeated. Older unscoped history remains in the ledger but does not suppress
the first scoped summary.
In either mode, omit `--db` to use the configured store. An explicit
`--db ""` exits 1 without reading or recording delivery in that store.

## Connect Claude Code

After trying the isolated demo, activate the environment used for installation:

```bash
prebrief init
prebrief enroll /path/to/your/project
```

Only enroll after `prebrief init` reports the store is ready. It exits nonzero
if the database cannot be opened or required columns are still missing after
setup. Use `prebrief doctor` for the full read-only diagnosis.

Enrollment and removal require an existing project directory. Use
`prebrief enroll .` for the current directory. An empty argument or a missing
path exits nonzero without creating a project or changing settings.

On Windows, the project argument can be a quoted path such as
`"C:\path\to\my-project"`. Enrollment updates that project's
`.claude/settings.json`, backs up existing settings before each
change, and leaves unrelated hooks in place. Removing Prebrief preserves
other hooks even when they share its matcher group. Repeating either operation
without a change creates no backup. Enrollment and removal exit nonzero on
failure. If settings contain malformed JSON or duplicate keys, neither command
rewrites the file or creates a backup. Resolve the conflicting entries first.

The generated command uses the enrolling Python interpreter;
keep that environment in place, or remove and re-enroll after moving it.

### Check project labels

Two unrelated folders named `web` can share
history by accident. An inherited, nonempty `PREBRIEF_PROJECT` takes
precedence over each folder's `.prebrief-project` marker. Without either,
Prebrief uses the folder name. Give each project a unique marker label
and reuse it for related worktrees. Use the same working directory path
as the hook: a symlink and its target can have different fallback names.
A marker in the target directory gives both paths the same label.

From the checkout, try three fictional folders in Bash. The subshell
ignores the override without changing your shell:

```bash
(
  set -e
  unset PREBRIEF_PROJECT
  d=$(mktemp -d)
  mkdir -p "$d/shop/web" "$d/shop/preview" "$d/museum/web"
  folders=(--group "$d/shop/web" "$d/shop/preview" --group "$d/museum/web")
  python -m prebrief check-projects "${folders[@]}" || test "$?" = 1
  printf '%s\n' shop > "$d/shop/web/.prebrief-project"
  printf '%s\n' shop > "$d/shop/preview/.prebrief-project"
  printf '%s\n' museum > "$d/museum/web/.prebrief-project"
  python -m prebrief check-projects "${folders[@]}" --json
)
```

Each `--group` expects one project, distinct from every other group.
The first check exits 1: the two `web` folders collide and the shop
worktrees split. The second exits 0: both shop folders now share a
label distinct from the museum. Invalid inputs exit 2. Supply at least
two distinct existing trusted directories in total.

The check opens no database and reports no paths or labels. It compares
effective labels in this process, not the live hook's environment.
Passing does not verify enrollment or enforce access controls.

### Check hook delivery

The adapter captures session starts/stops, tool names, paths, and a heuristic
tool-error flag. Task-aware build inlining is available when the Python API
receives a task on first contact (for example, `payload --task`); the hook's
initial session brief has no task. When the visible build exceeds the inline
row or decision cap, the matched block reports its scoped total and cap. The
overall payload budget can still trim the block. A complete inline goal row
counts as delivery of that goal; if it is cut, the goal can still appear in a
later update. The adapter does not infer
every plan or decision from arbitrary tool output. Verify that your client loads the hooks
and receives context; installed settings alone do not prove live delivery.
See the [Claude Code hook reference](https://code.claude.com/docs/en/hooks).

```bash
prebrief doctor
prebrief brief --project my-project
prebrief enroll /path/to/your/project --remove
```

`prebrief brief --db scratch.db --project my-project` reads one snapshot
without creating or migrating the store. Omit `--project` for the operator
view across **all projects**. Missing or incomplete stores now exit nonzero
instead of looking like an empty fleet. Run `prebrief init` to create a new
store intentionally. Individual brief sections remain best-effort; use
`doctor` for diagnostics. The WAL sidecar caveat below applies to both commands.
The brief’s 24-hour attention section excludes future and invalid timestamps
and uses the same time window as `prebrief stats`, including legacy ISO dates.
It ranks up to the 200 most recently recorded questions in scope, ignoring
non-question observations before applying that cap. The 24-hour risk section
also excludes older, future, and invalid tool-event timestamps. Error rates
need at least 20 calls per tool or 10 touches per path within that window.

The default store is `~/.prebrief/prebrief.db`. Set `PREBRIEF_DB` to use
another path. `prebrief doctor --db /path/to/scratch.db` selects a specific
store. Doctor opens an **existing** database read-only. It never creates the
store or its directory, migrates columns, or changes the journal mode. SQLite
may still create or update WAL sidecars (`-wal`, `-shm`). Checks see one
snapshot, including commits still in the WAL. A missing store, missing columns,
or a failed diagnostic query reports an error and exits nonzero. Use `--json`
for individual check results. To create a new store, run `prebrief init`.
The `schema.unique_keys` check also catches restored tables whose columns
are intact but whose keys for event deduplication, agent registration, or
delivery tracking are missing. Doctor reports these defects without repairing them.

`delivery.effectiveness` reports activity matches for delivery types handled
by the matcher (builds, decisions, claims, and risk refs). It reports other
deliveries, such as attention snapshots, separately; the bookkeeping entries
`manual` and `wm` count in neither group. A match is a heuristic, not proof
the agent acted on the item.

`memory.echo` checks current claim subjects in both `claim` and `claims`
for signs that a brief was fed back into memory, including the hook markers
`[fleet-context]` and `[fleet-update]`. It reports a count, not the claim
text. Review matches before retiring anything: a marker is a clue, not proof.

Other harnesses can call the Python API and place the resulting string into
their context. There is no bundled Codex enrollment adapter.

## Evidence and boundaries

The [checked-in synthetic run](bench/bench_results.json) recorded **3,661 →
651 characters (5.6× smaller)** between its first and second payloads.
That is a payload-size observation on a seeded workload, not an agent
productivity result or a universal compression ratio.

[CI](https://github.com/blakestone-x/prebrief/actions/workflows/tests.yml)
checks Linux, Windows, and macOS with Python 3.10 and 3.12. It exercises
regressions, installation, the offline demo, diagnostics, and the benchmark.
The [evaluation notes](EVALUATION.md) separate these public checks from the
author's historical private-fleet observations.

- Designed for cooperating agents under one trusted operator. Project labels
  are application scoping, not authentication or a database access boundary.
- Payloads label captured text as untrusted data. This helps communicate
  provenance; it does not make prompt injection impossible.
- Capture and composition favor continuing the agent session after a failure.
  An empty payload or successful hook exit does not prove successful capture.
- Oversized deltas can attempt local Ollama curation; `prebrief assess` also
  contacts local Ollama by default. If the verdict is unavailable or has invalid field
  types or an out-of-range confidence score, the report falls back to
  deterministic stats for manual review. The optional benchmark LLM probe can use a remote
  provider. See [data handling and network behavior](SECURITY.md).
- No published controlled study in this repository establishes a causal
  improvement in live agent outcomes.

## Read the implementation

| Area | Entry point |
|---|---|
| Storage and migrations | [store.py](prebrief/store.py) |
| Log-first capture | [client.py](prebrief/client.py) |
| Deterministic projection | [projector.py](prebrief/projector.py) |
| Briefs, budgets, and delivery | [brief.py](prebrief/brief.py), [inject.py](prebrief/inject.py) |
| CLI and Claude Code adapter | [cli.py](prebrief/cli.py), [hook.py](prebrief/hook.py) |
| Regression coverage | [tests](tests) |
| Method and limitations | [EVALUATION.md](EVALUATION.md), [PAPER.md](PAPER.md) |

Built by [Blake Stone](https://github.com/blakestone-x). Released under the
[MIT license](LICENSE). Research citation metadata is in [CITATION.cff](CITATION.cff).

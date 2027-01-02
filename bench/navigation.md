# Did the hint help find a file, or fix the task?

From the checkout root, run the offline demo without installing anything:

```sh
python -B -S bench/navigation.py --demo
```

The demo previews real Prebrief payloads from fictional data. File opens
and test results are scripted. It does not run an agent or measure whether
hints improve productivity.

Look for two gains and one loss under `opened`: a stale hint pushes the
target to fourth place. Of the two gains, one hinted run fails its test
and the other has no test result. Neither is a confirmed fix.

## Replay a pair

Save this as `pair.json`. Only the hinted run opens the target,
but both runs fail acceptance.

```json
[{
  "id": "export",
  "targets": ["src/csv.py"],
  "budget": 40,
  "baseline": {"brief": "Fix export.", "opens": ["main.py"], "accepted": false},
  "hinted": {"brief": "Fix export. Try `src/csv.py`.", "opens": ["src/csv.py"], "accepted": false}
}]
```

```sh
python -B -S bench/navigation.py pair.json
```

Expect one gain each for `surfaced` and `opened`, none for `accepted`.
For each metric, `baseline` and `hinted` count positives among `paired`
tasks. `gained` and `lost` count changes from false to true and vice versa.

- **Surfaced:** any target appears exactly, case included, between single
  backticks in the brief.
- **Opened:** any target is among the first three file opens. Repeats
  consume slots. Record events in order, or use `[]` for no opens.
- **Accepted:** supply an independent test result, `true` or `false`.
  Use `null` for missing evidence. If either side is missing, the pair
  counts as `unknown` for acceptance only. Separately,
  `opened_gain_acceptance` counts the hinted result on each task where only
  the hinted run opened a target in its first three events.

## Record your own traces

Keep the same task, checkout and acceptance test on both sides. Review
targets independently before scoring. Keep raw traces private: the scorer
prints aggregate counts, not paths or briefs. It trusts your observations;
it does not inspect the checkout or run the tests.

Use a nonempty UTF-8 JSON array up to 1 MiB with exactly the keys above.
Give each task a unique printable, nonblank string ID. Both briefs must
be nonblank and fit the same positive integer character `budget`.
List at least one target without duplicates. All paths are relative,
slash-separated; each component uses ASCII letters, digits or `_.+@-`
and cannot be `.` or `..`.

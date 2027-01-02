"""Score paired navigation traces offline. Print aggregate counts only."""

import json
import sys
from pathlib import Path

from navigation_score import score

MAX_BYTES = 1 << 20
USAGE = "usage: python -B -S bench/navigation.py (--demo | FILE | --pair REVIEW BASELINE HINTED)"


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def _reject_number(_value):
    raise ValueError("only integers are expected")


def read_rows(path: Path) -> list:
    if not path.is_file():
        raise ValueError("expected a regular file")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("file too large")
    rows = json.loads(data.decode("utf-8"), object_pairs_hook=_unique,
                      parse_constant=_reject_number, parse_float=_reject_number)
    if not isinstance(rows, list):
        raise ValueError("expected a JSON array")
    return rows


def main() -> int:
    args = sys.argv[1:]
    if args in (["--help"], ["-h"]):
        print(USAGE, __doc__,
              "FILE: already paired traces.",
              "--pair: join reviewed tasks with separate baseline and hinted traces by ID.",
              "Each file must be a UTF-8 JSON array, at most 1 MiB.", sep="\n")
        return 0
    demo = args == ["--demo"]
    pair = args[:1] == ["--pair"]
    paths = args[1:] if pair else args
    if not demo and (len(paths) != (3 if pair else 1) or any(p.startswith("-") for p in paths)):
        print(USAGE, file=sys.stderr)
        return 2
    try:
        if demo:
            from navigation_demo import demo_rows

            rows = demo_rows()
        elif pair:
            from navigation_pair import pair_rows

            review, baseline, hinted = (read_rows(Path(path)) for path in paths)
            rows = pair_rows(review, baseline, hinted)
        else:
            rows = read_rows(Path(args[0]))
        report = score(rows)
        print(json.dumps({**report, "demo": demo}, indent=2, allow_nan=False))
    except (OSError, ValueError, RecursionError):
        if pair:
            print("Invalid navigation pair. Check matching task IDs, trace roles and the 1 MiB limit per file.",
                  file=sys.stderr)
        else:
            print("Invalid navigation input. Check the paired rows and 1 MiB limit.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Merge results of side runs (e.g. Twee-only samples/passes) into a main checkpoint.

    python merge_checkpoints.py MAIN.json OTHER.json [OTHER2.json ...] -o MERGED.json
                                [--proven-statements proven.txt] [--dry-run]

Rules (never downgrades):
  * a result that is `proved` in OTHER replaces MAIN's entry when MAIN's is not proved
    (the winning prover, time and description come with it);
  * a `refuted` result replaces an `unknown` one; refuted vs proved is reported as a
    CONFLICT and left unchanged (exit code 3);
  * `unknown` never replaces anything;
  * proven_lemmas gets the new lemmas appended (deduplicated, order kept);
  * next_index is recomputed and the timestamp refreshed; all other keys are kept.
MAIN itself is never modified; the merged checkpoint goes to -o (written atomically).
With --proven-statements, writes every proved equation (index order, seed-file format).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("main", type=Path)
    ap.add_argument("others", type=Path, nargs="+")
    ap.add_argument("-o", "--output", type=Path, required=True)
    ap.add_argument("--proven-statements", type=Path, default=None)
    ap.add_argument("--dry-run", action="store_true", help="report only, write nothing")
    args = ap.parse_args()

    main_data = json.loads(args.main.read_text(encoding="utf-8"))
    by_index = {r["index"]: r for r in main_data["results"]}
    lemmas = list(main_data["proven_lemmas"])
    seen = set(lemmas)
    changes: Counter[str] = Counter()
    conflicts = 0

    for path in args.others:
        other = json.loads(path.read_text(encoding="utf-8"))
        for r in other["results"]:
            k = r["index"]
            cur = by_index.get(k)
            if cur is None:
                print(f"{path.name}: index {k} not in main checkpoint; skipped", file=sys.stderr)
                continue
            if r["status"] == "proved" and cur["status"] != "proved":
                if cur["status"] == "refuted":
                    print(f"CONFLICT index {k}: main refuted, {path.name} proved", file=sys.stderr)
                    conflicts += 1
                    continue
                by_index[k] = r
                changes[f"unknown->proved by {r.get('prover')}"] += 1
            elif r["status"] == "refuted" and cur["status"] == "unknown":
                by_index[k] = r
                changes["unknown->refuted"] += 1
            elif r["status"] == "refuted" and cur["status"] == "proved":
                print(f"CONFLICT index {k}: main proved, {path.name} refuted", file=sys.stderr)
                conflicts += 1
        for lemma in other["proven_lemmas"]:
            if lemma not in seen:
                seen.add(lemma)
                lemmas.append(lemma)

    results = [by_index[k] for k in sorted(by_index)]
    next_index = 0
    while next_index in by_index:
        next_index += 1
    merged = dict(main_data)
    merged.update(results=results, proven_lemmas=lemmas, next_index=next_index, timestamp=time.time())

    status = Counter(r["status"] for r in results)
    print(f"changes: {dict(changes) or 'none'}; totals now: {dict(status)}; lemmas {len(main_data['proven_lemmas'])} -> {len(lemmas)}")
    if not args.dry_run:
        tmp = args.output.with_name(args.output.name + ".tmp")
        tmp.write_text(json.dumps(merged, indent=2), encoding="utf-8")
        os.replace(tmp, args.output)
        print(f"wrote {args.output}")
        if args.proven_statements:
            lines = [
                r["equation"] if r["equation"].endswith(".") else r["equation"] + "."
                for r in results
                if r["status"] == "proved"
            ]
            args.proven_statements.write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"wrote {args.proven_statements} ({len(lines)} statements)")
    return 3 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())

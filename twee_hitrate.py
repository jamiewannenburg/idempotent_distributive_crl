#!/usr/bin/env python3
"""Hit rate by equation length from one or more attempts.tsv files.

    python twee_hitrate.py verification_output/attempts.tsv [more.tsv ...]
        [--bins 40,60,80,100,120,160]  [--by ops]  [--csv out.csv]

The last attempt per (index, provers, timeout) wins. Columns of attempts.tsv:
index length ops status prover time_s timeout_s provers timestamp.
`length` = characters of the equation text; `ops` = number of * and \\ operators.
"""
from __future__ import annotations

import argparse
import csv
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("files", type=Path, nargs="+")
    ap.add_argument("--by", choices=["length", "ops"], default="length")
    ap.add_argument("--bins", default=None, help="comma-separated upper bounds, e.g. 40,60,80,120")
    ap.add_argument("--csv", type=Path, default=None)
    args = ap.parse_args()

    latest: dict[tuple, dict] = {}
    for path in args.files:
        with open(path, encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle, delimiter="\t"):
                latest[(row["index"], row["provers"], row["timeout_s"])] = row
    if not latest:
        print("no attempts")
        return 1
    rows = list(latest.values())
    keys = sorted({(r["provers"], float(r["timeout_s"])) for r in rows})
    for provers, timeout in keys:
        sub = [r for r in rows if r["provers"] == provers and float(r["timeout_s"]) == timeout]
        vals = [int(r[args.by]) for r in sub]
        if args.bins:
            bounds = [int(b) for b in args.bins.split(",")]
        else:
            lo, hi = min(vals), max(vals)
            step = max(1, (hi - lo) // 8 + 1)
            bounds = list(range(lo + step - 1, hi + step, step))
        groups: dict[str, list[dict]] = defaultdict(list)
        for r, v in zip(sub, vals):
            b = next((b for b in bounds if v <= b), None)
            groups[f"<={b}" if b is not None else f">{bounds[-1]}"].append(r)
        order = [f"<={b}" for b in bounds] + [f">{bounds[-1]}"]
        print(f"\n== provers={provers}  timeout={timeout:g}s  attempts={len(sub)}  (by {args.by})")
        print(f"{'bin':>8} {'n':>6} {'proved':>7} {'rate':>7} {'median s':>9}  winners")
        out_rows = []
        total_p = 0
        for name in order:
            g = groups.get(name)
            if not g:
                continue
            proved = [r for r in g if r["status"] == "proved"]
            total_p += len(proved)
            med = statistics.median(float(r["time_s"]) for r in proved) if proved else float("nan")
            winners = dict(Counter(r["prover"] for r in proved))
            print(f"{name:>8} {len(g):>6} {len(proved):>7} {100*len(proved)/len(g):>6.1f}% {med:>9.1f}  {winners}")
            out_rows.append([provers, timeout, name, len(g), len(proved), f"{len(proved)/len(g):.4f}", f"{med:.2f}"])
        print(f"{'all':>8} {len(sub):>6} {total_p:>7} {100*total_p/len(sub):>6.1f}%")
        if args.csv:
            new = not args.csv.exists()
            with open(args.csv, "a", newline="", encoding="utf-8") as handle:
                w = csv.writer(handle)
                if new:
                    w.writerow(["provers", "timeout_s", "bin", "n", "proved", "rate", "median_proved_s"])
                w.writerows(out_rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())

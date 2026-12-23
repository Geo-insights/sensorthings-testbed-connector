"""Summarize a load.py log around a DDL window:  python summarize.py OUT.jsonl [DDL_START DDL_END]"""

from __future__ import annotations

import json
import sys
from collections import defaultdict

with open(sys.argv[1]) as f:
    rows = [json.loads(line) for line in f]
lo, hi = (float(sys.argv[2]), float(sys.argv[3])) if len(sys.argv) > 3 else (0.0, 0.0)
by: dict[str, list] = defaultdict(list)
for r in rows:
    by[r["kind"]].append(r)
fails = [r for r in rows if not r["ok"]]
print(f"requests {len(rows)}, failed {len(fails)}")
for kind, rs in sorted(by.items()):
    ms = sorted(r["ms"] for r in rs)
    near = [r["ms"] for r in rs if lo and r["t0"] <= hi and r["t0"] + r["ms"] / 1000 >= lo]
    print(f"  {kind:6} n={len(rs):4} p50={ms[len(ms)//2]:5}ms max={ms[-1]:5}ms"
          + (f"  overlapping DDL: n={len(near)} max={max(near, default=0)}ms" if lo else ""))
for r in fails[:10]:
    print("  FAIL", r)

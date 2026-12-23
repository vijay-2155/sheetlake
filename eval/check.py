"""Measure header detection (rules vs model) and prove no cell goes missing. Usage: check.py FOLDER LABELS.json"""
import json
import sys
import time
from pathlib import Path

from sheetlake.rows import train
from sheetlake.tables import find_tables, read_workbook, rule_header

folder, labels = Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text())
t0 = time.time()
model = train()
print(f"trained in {time.time() - t0:.1f}s")
rule_ok = model_ok = 0
for file in sorted({k.split("|")[0] for k in labels}):
    for sheet, grid, merges in read_workbook(folder / file):
        if (key := f"{file}|{sheet}") not in labels:
            continue
        rows = [i for i, r in enumerate(grid) if any(v is not None for v in r)]
        rule = rule_header([grid[i] for i in rows])
        rule = None if rule is None else rows[rule] + 1
        tables, skipped = find_tables(grid, merges, model)
        got = tables[0].header_row + 1 if tables and tables[0].header_row is not None else None
        seen = {(r, c) for t in tables for r in [*t.rows, *([t.header_row] if t.header_row is not None else [])] for c in t.columns}
        seen |= {(r, c) for r, cols, _ in skipped for c in cols}
        lost = [(r + 1, c) for r, row in enumerate(grid) for c, v in enumerate(row) if v is not None and (r, c) not in seen]
        rule_ok += rule == labels[key]
        model_ok += got == labels[key]
        print(f"{'ok ' if got == labels[key] else 'BAD'} want={labels[key]} model={got} rule={rule} lost={len(lost)} tables={[(t.header_row and t.header_row + 1, len(t.rows), len(t.columns), round(t.confidence, 2)) for t in tables]} skipped={len(skipped)} {key[:60]}")
print(f"rules {rule_ok}/{len(labels)}  model {model_ok}/{len(labels)}")

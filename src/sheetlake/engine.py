"""Folder of Excels in, DuckDB file and report out."""
import json
import re
from pathlib import Path

import duckdb
import pyarrow as pa

from .columns import clean, infer, is_serial, spread_columns
from .relate import ALIASES, find_copies, find_links, match_fields
from .rows import spaced, train
from .tables import CHECK, find_tables, read_workbook

ARROW = {"integer": pa.int64(), "decimal": pa.float64(), "date": pa.date32(), "datetime": pa.timestamp("us"), "boolean": pa.bool_()}


def slug(s, fallback="x"):
    return re.sub(r"\s+", "_", spaced(str(s or "").lower())).strip("_")[:50].strip("_") or fallback


def unique(names):
    seen, out = set(), []
    for n in names:
        name, k = n, 2
        while name in seen:
            name, k = f"{n}_{k}", k + 1
        seen.add(name)
        out.append(name)
    return out


def q(name):
    return '"' + name.replace('"', '""') + '"'


def letter(c):
    s = ""
    c += 1
    while c:
        c, r = divmod(c - 1, 26)
        s = chr(65 + r) + s
    return s


def run(folder, out, aliases=None, model=None):
    folder, out = Path(folder), Path(out)
    files = sorted(p for p in folder.rglob("*") if p.suffix.lower() in (".xlsx", ".xlsm", ".xls", ".xlsb") and not p.name.startswith(("~$", ".")))
    if not files:
        raise SystemExit(f"No Excel files in {folder}")
    model = model or train()
    aliases = {**ALIASES, **{k: ALIASES.get(k, []) + v for k, v in (aliases or {}).items()}}
    out.mkdir(parents=True, exist_ok=True)
    building = out / "data.building.duckdb"
    building.unlink(missing_ok=True)
    con = duckdb.connect(str(building))
    con.execute("CREATE TABLE _skipped (file VARCHAR, sheet VARCHAR, row INTEGER, reason VARCHAR, cells JSON)")
    report = dict(files=len(files), errors=[], tables=[], skipped=[], fields=[], links=[], copies=[])
    all_cols, plain, spread, taken = [], {}, {}, set()
    for path in files:
        file = str(path.relative_to(folder))
        try:
            sheets = list(read_workbook(path))
        except Exception as e:  # one bad file must not stop the rest
            report["errors"].append(dict(file=file, error=str(e)))
            continue
        for sheet, grid, merges in sheets:
            tables, skipped = find_tables(grid, merges, model)
            for row, cols, reason in skipped:
                cells = {letter(c): clean(grid[row][c]) for c in cols if grid[row][c] is not None}
                con.execute("INSERT INTO _skipped VALUES (?, ?, ?, ?, ?)", [file, sheet, row + 1, reason, json.dumps(cells, ensure_ascii=False)])
                report["skipped"].append(dict(file=file, sheet=sheet, row=row + 1, reason=reason))
            for t in tables:
                base = slug(f"{slug(path.stem)[:28]}__{slug(sheet)}")
                name = next(n for n in [base, *(f"{base}_{k}" for k in range(2, 10**6))] if n not in taken)
                taken.add(name)
                report["tables"].append(_store(con, name, file, sheet, grid, t, all_cols, plain, spread))
    report["copies"] = find_copies(plain, spread)
    report["fields"] = match_fields([c for c in all_cols if c["type"] != "empty" and not c["generated"] and not c["spread"]], aliases)
    report["links"] = find_links(con, all_cols, report["copies"], aliases)
    con.close()
    building.replace(out / "data.duckdb")
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str))
    (out / "report.md").write_text(markdown(report))
    return report


def typed(grid, t):
    """Column names, typed columns and, per row, the values that did not fit their column's type."""
    cols = [infer([grid[r][c] for r in t.rows]) for c in t.columns]
    names = unique([slug(n, f"column_{letter(c).lower()}") for n, c in zip(t.names, t.columns)])
    rescued = [{} for _ in t.rows]
    for n, col in zip(names, cols):
        for i, original in col["misfits"]:
            rescued[i][n] = original
    return names, cols, rescued


def _store(con, name, file, sheet, grid, t, all_cols, plain, spread_names):
    names, cols, rescued = typed(grid, t)
    data = {"_row": pa.array([r + 1 for r in t.rows], pa.int32())}
    data |= {n: pa.array(c["values"], ARROW.get(c["type"], pa.string())) for n, c in zip(names, cols)}
    data["_rescued"] = pa.array([json.dumps(r, ensure_ascii=False) if r else None for r in rescued], pa.string())
    con.register("incoming", pa.table(data))
    con.execute(f"CREATE TABLE {q(name)} AS SELECT * FROM incoming")
    con.unregister("incoming")

    spread = spread_columns(t.names, cols)
    long = None
    if spread:
        where, what, total, why, wrong = spread
        moved = [names[i] for i in where]
        long = dict(table=f"{name}__long", column=what, columns=moved, why=why, wrong_rows=[t.rows[i] + 1 for i in wrong])
        left = ", ".join(q(n) for n in [*moved, "_rescued", *([names[total]] if total is not None else [])])
        casts = ", ".join(f"CAST({q(m)} AS DOUBLE) AS {q(m)}" for m in moved)
        con.execute(f"CREATE TABLE {q(long['table'])} AS SELECT * FROM (UNPIVOT (SELECT * EXCLUDE ({left}), {casts} FROM {q(name)}) "
                    f"ON {', '.join(map(q, moved))} INTO NAME {q(what)} VALUE amount) WHERE amount <> 0")
        long["rows"] = con.execute(f"SELECT count(*) FROM {q(long['table'])}").fetchall()[0][0]

    for i, (n, c) in enumerate(zip(names, cols)):
        present = [str(v).lower() for v in c["values"] if v is not None]
        keys = set(present) if c["type"] != "decimal" else set()
        in_spread = bool(spread) and (i in spread[0] or i == spread[2])
        all_cols.append(dict(table=name, name=n, type=c["type"], keys=keys, unique=len(set(present)) / len(present) if present else 0,
                             generated=not t.names[i], spread=in_spread,
                             linkable=c["type"] in ("text", "integer", "phone", "email") and not is_serial(c) and not in_spread))
    spread_names[name] = set(long["columns"]) if long else set()
    plain[name] = {n: [None if v is None else str(v) for v in c["values"]]
                   for n, original, c in zip(names, t.names, cols) if original and not is_serial(c) and c["type"] != "empty"}
    return dict(name=name, file=file, sheet=sheet, header_row=None if t.header_row is None else t.header_row + 1, confidence=round(t.confidence, 2),
                rows=len(t.rows), first_row=t.rows[0] + 1, last_row=t.rows[-1] + 1, notes=t.notes, long=long,
                columns=[dict(name=n, original=o, position=letter(p), type=c["type"], confidence=round(c["confidence"], 2), note=c["note"],
                              misfits=len(c["misfits"]), examples=[v for _, v in c["misfits"][:3]]) for n, o, p, c in zip(names, t.names, t.columns, cols)])


def markdown(r):
    cell = lambda s: str(s).replace("|", "\\|").replace("\n", " ")
    pct = lambda x: f"{x:.0%}"
    check = [t for t in r["tables"] if t["header_row"] is None or t["confidence"] < CHECK]
    out = ["# Excel report", "", f"{r['files']} files, {len(r['tables'])} tables, {sum(t['rows'] for t in r['tables'])} rows. "
           f"{len(check)} tables need a check. {len(r['skipped'])} rows were set aside (see `_skipped` in data.duckdb).", ""]
    if r["errors"]:
        out += ["## Files that could not be read", ""] + [f"- {e['file']}: {e['error']}" for e in r["errors"]] + [""]
    out += ["## Tables", "", "| Table | File / sheet | Header row | Sure | Rows |", "|---|---|---|---|---|"]
    out += [f"| {t['name']} | {cell(t['file'])} / {cell(t['sheet'])} | {t['header_row'] or 'none'} | {pct(t['confidence'])}{' ⚠ check' if t in check else ''} | {t['rows']} |" for t in r["tables"]]
    if r["copies"]:
        out += ["", "## Copies and look-alikes", ""]
        out += [f"- `{c['a']}` ({c['rows_a']} rows) and `{c['b']}` ({c['rows_b']} rows): {c['shared_rows']} rows are the same. "
                + ("Likely a copy or a newer version: load one." if c["overlap"] >= 0.5 else "Same layout, different rows: can be stacked.") for c in r["copies"]]
    if r["fields"]:
        out += ["", "## Same field, different columns", "", "| Field | Sure | Columns |", "|---|---|---|"]
        out += [f"| {f['field']} | {pct(f['confidence'])} | {', '.join(f'{t}.{c}' for t, c in f['columns'])} |" for f in r["fields"]]
    if r["links"]:
        out += ["", "## Links between tables", "", "| From | To | Values found | Sure |", "|---|---|---|---|"]
        out += [f"| {'.'.join(x['child'])} | {'.'.join(x['parent'])} | {pct(x['inside'])} | {pct(x['confidence'])} |" for x in r["links"]]
    for t in r["tables"]:
        out += ["", f"## {t['name']}", ""] + [f"- ⚠ {n}" for n in t["notes"]]
        if t["long"]:
            out += [f"- {len(t['long']['columns'])} columns turned into rows in `{t['long']['table']}` ({t['long']['rows']} rows) because {t['long']['why']}."]
            if bad := t["long"]["wrong_rows"]:
                out += [f"- ⚠ {len(bad)} rows do not add up. Excel rows: {', '.join(map(str, bad[:20]))}{' ...' if len(bad) > 20 else ''}"]
        out += ["", "| Column | In Excel | Type | Sure | Values that did not fit |", "|---|---|---|---|---|"]
        out += [f"| {c['name']} | {c['position']}: {cell(c['original'] or '(no name)')} | {c['type']} | {pct(c['confidence'])} | "
                f"{str(c['misfits']) + ': ' + cell(', '.join(c['examples'])) if c['misfits'] else ''} {c['note']} |" for c in t["columns"]]
    return "\n".join(out) + "\n"

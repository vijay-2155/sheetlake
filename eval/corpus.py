"""Read a folder of strangers' Excel files and prove no cell is lost. Usage: corpus.py FOLDER [how many] [seconds per file]
Each file gets its own process, so one bad file cannot stop the run."""
import json
import multiprocessing as mp
import random
import re
import resource
import sys
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path

from sheetlake.columns import NULLS, clean, number, spread_columns
from sheetlake.engine import typed
from sheetlake.rows import train
from sheetlake.tables import CHECK, find_tables, read_workbook

MODEL = None


def one(path, pipe):
    resource.setrlimit(resource.RLIMIT_AS, (4 << 30, 4 << 30))
    out = Counter()
    try:
        try:
            sheets = list(read_workbook(path))
        except Exception as e:
            pipe.send(("unreadable", f"{type(e).__name__}: {e}"[:120], {}))
            return
        for name, grid, merges in sheets:
            tables, skipped = find_tables(grid, merges, MODEL)
            full = {(r, c) for r, row in enumerate(grid) for c, v in enumerate(row) if v is not None}
            seen = {(r, c) for t in tables for r in [*t.rows, *([t.header_row] if t.header_row is not None else [])] for c in t.columns} | {(r, c) for r, cols, _ in skipped for c in cols}
            out["sheets"] += bool(full)
            out["cells"] += len(full)
            out["lost cells"] += len(full - seen)
            for t in tables:
                _, cols, rescued = typed(grid, t)
                spread_columns(t.names, cols)
                out["tables"] += 1
                out["rows"] += len(t.rows)
                out["tables with a header"] += t.header_row is not None
                out["tables to check"] += t.header_row is None or t.confidence < CHECK
                for i, r in enumerate(t.rows):
                    for c, col in zip(t.columns, cols):
                        v, got = grid[r][c], col["values"][i]
                        if v is None or clean(v).lower() in NULLS or any(clean(v) == x for x in rescued[i].values()):
                            continue
                        out["values dropped"] += got is None and clean(v) != ""
                        if isinstance(v, datetime):
                            out["values changed"] += clean(got) not in (clean(v), clean(v).removesuffix("T00:00:00"))
                        elif isinstance(v, (int, float)) and got is not None and str(got) != clean(v):
                            as_date = isinstance(got, date) and (datetime(got.year, got.month, got.day) - datetime(1899, 12, 30)).days == v
                            out["values changed"] += not as_date and float(number(got) if number(got) is not None else re.sub(r"\D", "", str(got)) or "nan") != float(v)
        pipe.send(("ok", "", dict(out)))
    except MemoryError:
        pipe.send(("out of memory", "", {}))
    except BaseException:
        pipe.send(("CRASH", "".join(traceback.format_exc().splitlines(True)[-3:]), {}))


def run(path):
    a, b = mp.get_context("fork").Pipe(False)
    p = mp.get_context("fork").Process(target=one, args=(path, b), daemon=True)
    t = time.time()
    p.start()
    b.close()
    try:
        result = a.recv() if a.poll(LIMIT) else ("too slow", "", {})
    except EOFError:
        result = ("CRASH", "the process died", {})
    p.kill()
    p.join()
    a.close()
    return path, time.time() - t, *result


if __name__ == "__main__":
    LIMIT = float(sys.argv[3]) if len(sys.argv) > 3 else 20
    files = sorted(p for p in Path(sys.argv[1]).rglob("*") if p.suffix.lower() in (".xls", ".xlsx", ".xlsm", ".xlsb"))
    random.Random(1).shuffle(files)
    files = files[: int(sys.argv[2]) if len(sys.argv) > 2 else None]
    MODEL, t0 = train(), time.time()
    with ThreadPoolExecutor(10) as pool:
        done = list(pool.map(run, files))
    total, times = Counter(), sorted(d[1] for d in done)
    for d in done:
        total.update(d[4])
    print(f"{len(done)} files in {time.time() - t0:.0f}s: {dict(Counter(d[2] for d in done))}")
    print({k: f"{v:,}" for k, v in total.items()})
    print(f"seconds per file: half under {times[len(times) // 2]:.2f}, 99% under {times[int(len(times) * .99)]:.2f}, slowest {times[-1]:.1f}")
    for kind in ("CRASH", "too slow", "out of memory", "unreadable"):
        for why, n in Counter(d[3] for d in done if d[2] == kind).most_common(6):
            print(f"-- {kind} x{n}: {why}\n   e.g. {[str(d[0].relative_to(sys.argv[1])) for d in done if d[2] == kind and d[3] == why][:3]}")
    for d in sorted((d for d in done if d[4].get("lost cells") or d[4].get("values dropped") or d[4].get("values changed")), key=lambda d: -sum(d[4].get(k, 0) for k in ("lost cells", "values dropped", "values changed")))[:8]:
        print("-- lost or dropped:", d[0].relative_to(sys.argv[1]), {k: v for k, v in d[4].items() if v and k in ("lost cells", "values dropped", "values changed", "cells")})

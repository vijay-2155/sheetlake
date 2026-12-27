"""Does the engine understand a sheet the way people do? Compares it with StatSheets: 737 sheets of 14 statistics offices, tables and headings marked by hand.
Usage: understand.py FOLDER   The unpacked download of https://zenodo.org/records/21975228. Its .ods and .csv files are left out."""
import csv
import signal
import sys
import tempfile
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from openpyxl.utils import range_boundaries

from sheetlake.rows import train
from sheetlake.tables import CHECK, find_tables, read_workbook

MODEL, KIND, HEADER, DATA, LIMIT = None, {b"PK": ".xlsx", b"\xd0\xcf": ".xls"}, 1, 2, 90


def squeeze(empty):
    """The labels are on a smaller grid, where 3 or more empty lines in a row became 2. Gives the place of each kept line in the sheet."""
    keep, run = [], 0
    for i, e in enumerate(empty):
        run = run + 1 if e else 0
        if run <= 2:
            keep.append(i)
    return keep


def load(path, tab):
    kind = KIND.get(path.read_bytes()[:2])
    if path.suffix in (".ods", ".csv") or kind is None:
        return "not an Excel file"
    with tempfile.TemporaryDirectory() as tmp:
        if path.suffix.lower() not in (".xls", ".xlsx"):  # some files were saved without an ending
            path = Path(tmp, "sheet" + kind)
            path.write_bytes(Path(ROOT, M["file_path"]).read_bytes())
        try:
            return next(((g, merges) for name, g, merges in read_workbook(path) if name.strip() == tab.strip()), "tab not found")
        except TimeoutError:
            raise
        except Exception as e:
            return f"unreadable: {type(e).__name__}"


def score(m):
    global M
    M = m
    got = load(ROOT / m["file_path"], m["sheet_name"])
    if isinstance(got, str):
        return got, []
    (grid, merges), z = got, np.load(ROOT / m["labels_path"], allow_pickle=False)
    full, (down, right) = np.array([[v is not None for v in r] for r in grid], bool), map(int, z["anchor_labels"])
    if not full.any():
        return "empty", []
    rows, cols, best = squeeze(~full.any(1)), squeeze(~full.any(0)), (0, {})
    for dr in {0, down, -down}:
        for dc in {0, right, -right}:
            at = {(rows[i + dr], cols[j + dc]): int(z["labels"][i, j]) for i, j in zip(*np.nonzero(z["labels"])) if 0 <= i + dr < len(rows) and 0 <= j + dc < len(cols)}
            best = max(best, (sum(full[k] for k in at) / full.sum(), at), key=lambda b: b[0])
    share, at = best
    if share < 0.95:
        return "labels do not line up with the sheet", []
    tables, skipped = find_tables(grid, merges, MODEL)
    why = {(r, c): reason for r, cs, reason in skipped for c in cs}
    boxes = [range_boundaries(b.decode()) for b in z["ranges_original"]]
    out = []
    for box in boxes:
        left, top, end, bottom = box
        inside = {k: v for k, v in at.items() if top - 1 <= k[0] < bottom and left - 1 <= k[1] < end and full[k]}
        data, dcols = {r for (r, _), v in inside.items() if v == DATA}, {c for (_, c), v in inside.items() if v == DATA}
        if not data:
            continue
        heads = {r for (r, _), v in inside.items() if v == HEADER and r < min(data)}
        t = max(tables, key=lambda t: len(data & set(t.rows)) * len(dcols & set(t.columns)), default=None)
        if not t or not data & set(t.rows):
            out.append((["not found"], False))
            continue
        have = data & set(t.rows) | {r for r in data if any("total" in why.get((r, c), "") for c in dcols)}  # total rows are set aside on purpose
        others = [b for b in boxes if b != box and set(range(b[0] - 1, b[2])) & set(t.columns) and any(b[1] - 1 <= r < b[3] and not top - 1 <= r < bottom for r in t.rows)]
        wrong = [w for w, x in (("heading", t.header_row not in heads if heads else t.header_row is not None), ("rows", len(have) < 0.95 * len(data)),
                                ("columns", len(dcols & set(t.columns)) < 0.95 * len(dcols)), ("mixed with another table", others)) if x]
        out.append((wrong, t.header_row is None or t.confidence < CHECK))
    return "used", out


def one(m):
    def stop(*_):
        raise TimeoutError
    signal.signal(signal.SIGALRM, stop)
    signal.alarm(LIMIT)
    try:
        return m["source"].removesuffix("_spreadsheets"), *score(m)
    except TimeoutError:
        return m["source"], f"over {LIMIT} seconds", []
    finally:
        signal.alarm(0)


def line(name, tables):
    n = Counter("right" if not wrong else "wrong, marked for checking" if marked else "wrong, NOT marked" for wrong, marked in tables)
    print(f"{name:10} {len(tables):4} tables | " + " | ".join(f"{k} {n[k]} ({n[k] / len(tables):.0%})" for k in ("right", "wrong, marked for checking", "wrong, NOT marked"))
          + f" | right but marked {sum(marked and not wrong for wrong, marked in tables) / len(tables):.0%}")


if __name__ == "__main__":
    ROOT, MODEL = next(Path(sys.argv[1]).rglob("dataset/manifest.csv")).parent, train()
    with ProcessPoolExecutor(8) as pool:
        done = list(pool.map(one, csv.DictReader(open(ROOT / "manifest.csv", encoding="utf-8-sig")), chunksize=2))
    print(f"{len(done)} sheets: {dict(Counter(why for _, why, _ in done))}")
    line("all", [t for _, _, ts in done for t in ts])
    for s in sorted({s for s, _, ts in done if ts}):
        line(s, [t for name, _, ts in done if name == s for t in ts])
    for marked in (False, True):
        print("wrong and marked:" if marked else "wrong and NOT marked:", Counter(" + ".join(w) for _, _, ts in done for w, m in ts if w and m == marked).most_common(6))

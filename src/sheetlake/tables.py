"""Find every table in a sheet. Nothing is dropped silently: each unused row is returned with a reason."""
import re
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass, field
from datetime import time, timedelta
from statistics import median

from python_calamine import CalamineWorkbook

from .columns import NULLS, SHORT, number, phone
from .rows import blank, header_scores, is_total, kind, period_header, serial_date

HEADER_MIN = 0.3
CHECK = 0.65  # below this a table is marked for checking
SCAN = 60  # rows checked for a header at the top of a block
UNIT = re.compile(r"\b(?:in|rs\.?|inr|₹)\s*(lakhs?|lacs?|crores?|thousands?|millions?|000s?)\b", re.I)
COUNT = re.compile(r"(\()?(\d{1,3})(?(1)\)|)")  # 3 or (3)
HIDDEN = re.compile(r"[^\w\s]{1,3}|\((?:\w|[^\w\s]{1,3})\)|n\.?[ad]\.?", re.I)  # stands for a value that is not given: .. (D) (*) n.a.
CONTINUED = re.compile(r"\bcont(?:inued|inuation|d|\.)|\bsuite\b", re.I)
DITTO = {'"', "''", "〃", "-do-"}


@dataclass
class Table:
    header_row: int | None  # 0-based sheet row, None when the sheet has no header
    confidence: float
    columns: list  # 0-based sheet columns
    names: list
    rows: list  # 0-based sheet rows
    notes: list = field(default_factory=list)


def _cell(v):
    """Clock times, durations and TRUE/FALSE become text, so the rest only meets text, numbers and dates."""
    if blank(v):
        return None
    return str(v).upper() if isinstance(v, bool) else str(v) if isinstance(v, (time, timedelta)) else v


def read_workbook(path):
    """Yield (sheet name, grid, merged ranges). The grid starts at A1 so positions match Excel."""
    book = CalamineWorkbook.from_path(str(path))
    for name in book.sheet_names:
        sheet = book.get_sheet_by_name(name)
        grid = sheet.to_python(skip_empty_area=False)
        width = max(map(len, grid), default=0)
        merges = sheet.merged_cell_ranges or []
        yield name, _fill_down([[_cell(v) for v in r] + [None] * (width - len(r)) for r in grid], merges), merges


def _is_amount(v):
    return number(v) is not None and not phone(v)


def _fill_down(grid, merges):
    """Excel keeps a merged cell's value in its first row only, but it holds for every row it covers. So does a ditto mark.
    A merged number is not copied, because every sum would grow. Empty rows stay empty, and total rows must still look like totals."""
    real = [any(v is not None for v in r) and not is_total(r) for r in grid]
    for (top, left), (bottom, _) in merges:
        if top >= len(grid) or left >= len(grid[top]) or grid[top][left] is None or _is_amount(grid[top][left]):
            continue
        for r in range(top + 1, min(bottom + 1, len(grid))):
            if real[r] and grid[r][left] is None:
                grid[r][left] = grid[top][left]
    for above, row in zip(grid, grid[1:]):
        for c, v in enumerate(row):
            if isinstance(v, str) and v.strip().lower() in DITTO and above[c] is not None:
                row[c] = above[c]
    return grid


def _jaccard(a, b):
    return len(a & b) / len(a | b) if a | b else 0


def _column_blocks(grid):
    """Side-by-side tables: split at empty columns, then rejoin parts that fill the same rows (a spacer column)."""
    used = [c for c in range(len(grid[0])) if any(r[c] is not None for r in grid)]
    runs = []
    for c in used:
        if runs and c == runs[-1][-1] + 1:
            runs[-1].append(c)
        else:
            runs.append([c])

    def filled(run, share):
        return {i for i, r in enumerate(grid) if sum(r[c] is not None for c in run) >= max(1, share * len(run))}

    def labels(run):
        first = next(r for r in grid if sum(r[c] is not None for c in run) >= max(1, len(run) / 2)) if filled(run, 0.5) else []
        return {str(first[c]).lower() for c in run if first and kind(first[c]) == "T"}

    blocks = []
    for run in runs:
        if blocks:
            last = blocks[-1]
            same_rows = max(_jaccard(filled(last, 0), filled(run, 0)), _jaccard(filled(last, 0.5), filled(run, 0.5))) >= 0.8
            if (same_rows or len(run) == 1 or len(last) == 1) and 2 * len(labels(last) & labels(run)) < max(2, min(len(labels(last)), len(labels(run)))):
                last += run
                continue
        blocks.append(list(run))
    return blocks


def _profile(grid, rows, cols):
    """Per column: share of each cell kind, plus typical length, over the given rows."""
    out = []
    for c in cols:
        values = [grid[r][c] for r in rows if grid[r][c] is not None]
        kinds = Counter(map(kind, values))
        out.append(({k: n / len(values) for k, n in kinds.items()}, median(len(str(v).removesuffix(".0")) for v in values), len(values) / len(rows)) if values else None)
    return out


def _hidden(v):
    return kind(v) == "T" and (v.strip().lower() in NULLS or bool(HIDDEN.fullmatch(v.strip())))


def _fit(grid, rows, cols, profile):
    """How well rows match a table's columns: average share of the column that has the same cell kind. A mark for a hidden number says nothing."""
    amounts = {i for i, p in enumerate(profile) if p and p[0].get("N", 0) >= 0.5}
    scores = [profile[i][0].get(kind(v), 0) if profile[i] else 0 for r in rows for i, c in enumerate(cols)
              if (v := grid[r][c]) is not None and not (i in amounts and _hidden(v))]
    return sum(scores) / len(scores) if scores else 0


def _alike(a, b):
    if not a or not b:
        return -0.3
    kinds = sum(min(a[0].get(k, 0), b[0].get(k, 0)) for k in "DNT")
    return kinds + min(a[1], b[1]) / max(a[1], b[1]) - 1 + (1 - abs(a[2] - b[2])) * 0.2


def _align(old, new):
    """Match shifted columns in order (Needleman-Wunsch). Returns {new index: old index}."""
    gap = -0.1
    best = [[(gap * (i + j), None) for j in range(len(new) + 1)] for i in range(len(old) + 1)]
    for i in range(1, len(old) + 1):
        for j in range(1, len(new) + 1):
            best[i][j] = max((best[i - 1][j - 1][0] + _alike(old[i - 1], new[j - 1]), "both"),
                             (best[i - 1][j][0] + gap, "old"), (best[i][j - 1][0] + gap, "new"))
    i, j, pairs = len(old), len(new), {}
    while i and j:
        step = best[i][j][1]
        if step == "both" and _alike(old[i - 1], new[j - 1]) > 0:
            pairs[j - 1] = i - 1
        i, j = i - (step != "new"), j - (step != "old")
    return pairs


def _names(grid, header, cols, merges):
    """Column names. The rows above are used only to fill a missing name or tell repeated names apart."""
    top = [grid[header][c] for c in cols]
    if period_header(top):
        top = [serial_date(v) or v for v in top]
    leaf = [None if v is None else label(v) for v in top]
    spans = {(r1, c1): c2 for (r1, c1), (r2, c2) in merges}
    for row in range(header - 1, max(-1, header - 4), -1):
        repeated = {n for n, k in Counter(leaf).items() if n and k > 1}
        wide = sum(spans.get((row, c), c) > c and grid[row][c] is not None for c in cols) >= 2  # merged groups, such as 2024 and 2025
        if not wide and (row < header - 1 or sum(kind(grid[row][c]) == "T" for c in cols) < 2):
            break
        current, until = None, -1
        for i, c in enumerate(cols):
            if grid[row][c] is not None:
                current, until = label(grid[row][c]), spans.get((row, c), 10**6)
            g = current if c <= until else None
            if g and leaf[i] in repeated:
                leaf[i] = f"{g} {leaf[i]}"
            elif g and not leaf[i] and grid[row][c] is not None:
                leaf[i] = g
    return leaf


def label(v):
    if kind(v) == "D":
        return v.strftime("%Y-%m-%d")
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    return re.sub(r"\s+", " ", str(v)).strip()


def rule_header(rows):
    """Plain-rule header pick, kept as the baseline the model is measured against."""
    fills = [sum(v is not None for v in r) for r in rows[:SCAN]]
    need = max(2, 0.6 * max(fills))
    return next((i for i, r in enumerate(rows[:SCAN]) if fills[i] >= need and sum(kind(v) == "T" for v in r) >= 0.6 * fills[i]), None)


def find_tables(grid, merges, model):
    """Returns (tables, skipped) where skipped is [(row, columns, reason)]."""
    tables, skipped = [], []
    if not grid or not any(v is not None for r in grid for v in r):
        return tables, skipped
    for cols in _column_blocks(grid):
        numbers, heading = [i for i, r in enumerate(grid) if any(r[c] is not None for c in cols)], None
        while numbers:
            numbers, counted = _uncount(grid, cols, numbers, skipped)
            numbers, heading = _block(grid, merges, model, cols, numbers, counted or heading, tables, skipped)
    _same_heading(grid, tables)
    for t in tables:
        if notes := _merged(grid, merges, t, skipped):
            t.confidence = min(t.confidence, 0.5)
            t.notes += notes
        if t.header_row is not None:
            _doubt(grid, t)
    return sorted(tables, key=lambda t: (t.rows[0], t.columns[0])), skipped


def _uncount(grid, cols, numbers, skipped):
    """Set aside a line that only counts the columns, (1) (2) (3). The line above it is the heading. Returns the other lines and that heading.
    Plain 1 2 3 4 could be a record, so then the line below must hold words."""
    for k in range(1, min(SCAN, len(numbers) - 1)):
        found = [(c, COUNT.fullmatch(label(grid[numbers[k]][c]))) for c in cols if grid[numbers[k]][c] is not None]
        if len(found) < 3 or not all(m for _, m in found):
            continue
        counts, plain = [int(m[2]) for _, m in found], not all(m[1] for _, m in found)
        if counts[0] > 2 or any(b - a != 1 for a, b in zip(counts, counts[1:])) or plain and (len(found) < 4 or all(kind(grid[numbers[k + 1]][c]) != "T" for c, _ in found)):
            continue
        for h in range(k - 1, max(-1, k - 5), -1):  # lines between them hold only a merged name
            above = [kind(grid[numbers[h]][c]) for c in cols]
            if 2 * sum(map(bool, above)) < len(found):
                if len({grid[numbers[h]][c] for c in cols} - {None}) > 1:
                    break
            elif "T" in above:
                skipped += [(numbers[k], cols, "column numbers under the heading"), *((numbers[i], cols, "extra heading line") for i in range(h + 1, k))]
                return numbers[:h + 1] + numbers[k + 1:], numbers[h]
    return numbers, None


def _same_heading(grid, tables):
    """Tables under each other with one heading differ only by the line above them, and their records do not hold it."""
    groups = {}
    for t in tables:
        if t.header_row is not None:
            groups.setdefault((tuple(t.columns), tuple(t.names)), []).append(t)
    for group in groups.values():
        for t in group if len(group) > 1 else []:
            above = ([v for c in t.columns if (v := grid[r][c]) is not None] for r in range(t.header_row - 1, max(-1, t.header_row - 6), -1))
            title = next((label(line[0]) for line in above if len(line) == 1 and kind(line[0]) == "T"), None)
            t.confidence = min(t.confidence, 0.5)
            t.notes.append(f"{len(group)} tables on this tab have this heading. " + (f'The line above this one says "{title[:80]}". ' if title else "") + "Its records do not say which table they come from.")


def _merged(grid, merges, t, skipped):
    """Set aside lines that are one cell merged across the table, and find merged amounts. Returns what a person should know."""
    rows, cols, notes = set(t.rows), set(t.columns), []
    across = {r1 for (r1, c1), (r2, c2) in merges if r1 == r2 and r1 in rows and 2 * len(cols & set(range(c1, c2 + 1))) > max(2, len(cols))
              and all(c1 <= c <= c2 for c in cols if grid[r1][c] is not None)}
    if across and across < rows:
        t.rows = [r for r in t.rows if r not in across]
        skipped += [(r, t.columns, "one cell merged across the table") for r in sorted(across)]
        if any(r < t.rows[-1] for r in across):  # below the last record it is only a note
            notes.append(f"Set aside {_some(across)}: one cell merged across the table. If it names the group of rows under it, those records do not say so.")
    amounts = {r1 for (r1, c1), (r2, _) in merges if r2 > r1 and r1 in rows and c1 in cols and r1 + 1 in rows and grid[r1][c1] is not None and _is_amount(grid[r1][c1])}
    if amounts:
        notes.append(f"A number is merged over several rows from {_some(amounts)}. It was kept on the first row only, so that sums stay right.")
    return notes


def _some(rows):
    rows = sorted(rows)
    return f"Excel row{'s' * (len(rows) > 1)} {', '.join(str(r + 1) for r in rows[:10])}{' ...' if len(rows) > 10 else ''}"


def _words_over_numbers(grid, t):
    """Proof that the heading is one, whatever the model says: only words, and every column of numbers or dates, two at least, has one.
    A second line of words in those columns may head another table, so then it proves nothing."""
    amounts = []
    for c in t.columns:
        kinds = [kind(grid[r][c]) for r in t.rows if grid[r][c] is not None and not _hidden(grid[r][c])]
        if 2 * sum(k in ("N", "D") for k in kinds) > len(kinds):
            amounts.append(c)

    def words(r):
        return sum(kind(grid[r][c]) == "T" and not _hidden(grid[r][c]) for c in amounts)
    return len(amounts) >= 2 and words(t.header_row) == len(amounts) and all(kind(grid[t.header_row][c]) in ("T", "") for c in t.columns) and not any(words(r) >= 2 for r in t.rows[1:])


def _doubt(grid, t):
    """A heading can look right on something that is not a plain list. Mark it, and say why."""
    if t.confidence < CHECK and not t.notes and _words_over_numbers(grid, t):
        t.confidence = CHECK
    filled = [sum(grid[r][c] is not None for r in t.rows) for c in t.columns]
    if len(t.rows) >= 3 and max(filled) < 0.9 * len(t.rows):
        t.confidence = min(t.confidence, 0.5)
        t.notes.append("No column is filled on every row: this may be a form, a chart or notes instead of a list.")
    first = next((i for i, name in enumerate(t.names) if name), 0)  # the columns that say what the row is are often left without a name
    unnamed = sum(grid[r][c] is not None and not _hidden(grid[r][c]) for c, name in list(zip(t.columns, t.names))[max(1, first):] if not name for r in t.rows)
    if unnamed > 0.2 * sum(filled):
        t.confidence = min(t.confidence, 0.5)
        t.notes.append("Many values are in columns without a name.")
    if len(t.rows) >= 5 and 2 * filled[0] < len(t.rows) <= max(filled) / 0.9 and kind(grid[t.rows[0]][t.columns[0]]) in ("T", "D"):
        t.confidence = min(t.confidence, 0.5)
        t.notes.append(f"The first column is empty on {len(t.rows) - filled[0]} of {len(t.rows)} rows. If its value also holds for the rows under it, that was not filled in.")
    short = [t.names[i] or f"column {i + 1}" for i, c in enumerate(t.columns) if sum(kind(grid[r][c]) == "T" and bool(SHORT.match(grid[r][c].strip())) for r in t.rows) >= 2]
    if short:
        t.confidence = min(t.confidence, 0.5)
        t.notes.append(f"Amounts are shortened in {', '.join(short)}, such as 10k or 1.5L. They were not turned into numbers: K, L and Cr can mean several things.")
    units = {m[1].lower() for row in grid[max(0, t.header_row - 6):t.header_row + 1] for c in t.columns if kind(row[c]) == "T" and (m := UNIT.search(row[c]))}
    if units:
        t.confidence = min(t.confidence, 0.5)
        t.notes.append(f"The heading says that amounts are in {', '.join(sorted(units))}. They were kept as written, not multiplied.")
    if gap := next(((a, b) for a, b in zip(t.rows, t.rows[1:]) if b - a > 6 and sum(not is_total([grid[r][c] for c in t.columns]) for r in range(a + 1, b)) >= 6), None):
        t.confidence = min(t.confidence, 0.5)
        t.notes.append(f"Six or more rows between Excel rows {gap[0] + 1} and {gap[1] + 1} are empty or no records. What stands below may be another table.")
    mixed = sum(p is not None and max(p[0].values()) < 0.7 for p in _profile(grid, t.rows, t.columns))
    if len(t.rows) >= 3 and mixed >= 3 and 2 * mixed > len(t.columns):
        t.confidence = min(t.confidence, 0.5)
        t.notes.append("Most columns mix text, numbers and dates: the sheet may be sideways, with one record per column.")


def _next_table(rows, starts, head, good):
    """Another table under this one: after an empty row come its titles, if any, and then a heading. Returns (its first line, its heading if certain) or None."""
    single = [sum(v is not None for v in r) == 1 and any(kind(v) == "T" for v in r) for r in rows]

    def words(k):
        return k + 1 < len(rows) and not any(kind(v) in ("N", "D") for v in rows[k]) and sum(v is not None and not _hidden(v) for v in rows[k]) >= 2

    def over_numbers(k):
        """Words in columns that hold numbers both above and below them."""
        if not words(k):
            return False
        near = [rows[max(head + 1, k - 30):k], rows[k + 1:k + 8]]
        return sum(v is not None and all(2 * sum(kind(r[c]) == "N" for r in part) > sum(r[c] is not None for r in part) for part in near) for c, v in enumerate(rows[k])) >= 2

    begin = None
    for k, end in zip(starts, starts[1:] + [len(rows)]):
        if k <= head + 1:
            continue
        j = next((i for i in range(k, end) if not single[i]), end)
        if j == end:  # only titles or notes: they go with the heading that follows, if one does
            begin = k if begin is None else begin
            continue
        first, begin = k if begin is None else begin, None
        if j - k > 4 or first == head + 1:
            continue
        again = next((j + d for d in range(min(3, head + 1)) if j + d + 1 < len(rows) and rows[j:j + d + 1] == rows[head - d:head + 1]), None)  # with the same heading lines above it
        if again is not None:  # a long list repeats its heading on each page: that is a new table only under a new title
            old = {label(v) for r in rows[:head] for v in r if v is not None}
            titles = [label(v) for i in range(first, j) for v in rows[i] if v is not None]
            if any(t not in old for t in titles) and not any(CONTINUED.search(t) for t in titles):
                return first, again
        elif first - head <= 2:  # one line under a heading is hardly a table: it may be a part of the heading
            continue
        elif over_numbers(j):
            while words(j + 1):  # the last of several heading lines names the columns
                j += 1
            return first, j
        elif end - j >= 2 and good(j, 0.6):
            return first, None
    return None


def _block(grid, merges, model, cols, numbers, heading, tables, skipped):
    """Reads the first table of these lines. heading: its sheet row, if known. Returns the lines of the next table and its heading."""
    rows = [[grid[i][c] for c in cols] for i in numbers]
    starts = [k for k in range(1, len(numbers)) if numbers[k] - numbers[k - 1] > 1]
    width = [sum(v is not None for v in r) for r in rows]
    firsts = [next((j for j in range(k, min(k + 5, len(rows))) if width[j] > 1), k) for k in starts]  # after the titles
    later = sorted({*starts, *firsts})
    scores = header_scores(model, rows, numbers, sorted({*range(min(SCAN, len(rows)))} | {k + d for k in later if k <= SCAN for d in (0, 1) if k + d < len(rows)}))

    def score(k):
        if k not in scores and (at := bisect_left(later, k)) < len(later) and later[at] == k:  # some at a time: the next table is often near
            scores.update(header_scores(model, rows, numbers, sorted({j + d for j in later[at:at + 100] for d in (0, 1) if j + d < len(rows)})))
        return scores.get(k, 0.0)

    def good(k, need=HEADER_MIN):
        return k + 1 < len(rows) and width[k] >= min(2, len(cols)) and score(k) >= need

    head = numbers.index(heading) if heading is not None else next((k for k in range(min(SCAN, len(rows))) if good(k)), None)
    if heading is None and head is not None and good(head + 1) and scores[head + 1] >= scores[head] and (numbers[head + 1] == numbers[head] + 1 or width[head + 1] > width[head]):
        head += 1  # two-level header, or a line above it: the lower row names the columns
    skipped += [(numbers[k], cols, "above the table") for k in range(head or 0)]
    if head is None and len(rows) == 1:
        skipped += [(n, cols, "a single line, not a table") for n in numbers]
        return [], None
    if head is None:
        _add(grid, cols, None, 0.0, [None] * len(cols), numbers, ["No header row found. Name the columns by hand."], tables, skipped)
        return [], None

    rest, heading = [], None
    if under := _next_table(rows, starts, head, good):
        rest, heading = numbers[under[0]:], None if under[1] is None else numbers[under[1]]
        numbers, rows, starts = numbers[:under[0]], rows[:under[0]], [k for k in starts if k < under[0]]
    names = _names(grid, numbers[head], cols, merges)
    edges = [head + 1] + [k for k in starts if k > head + 1] + [len(rows)]
    segments = [list(range(a, b)) for a, b in zip(edges, edges[1:]) if a < b]
    main = next((s for s in segments if len(s) >= 2), segments[0])
    profile = _profile(grid, [numbers[k] for k in main], cols)
    big = max(segments, key=len)
    if len(main) <= 4 and len(big) >= max(5, 3 * len(main)) and not good(big[0], 0.6):
        # units or codes under the heading, an empty row, then the data: the first lines still belong to the heading
        body = _profile(grid, [numbers[k] for k in big], cols)
        filled = [i for i, p in enumerate(body) if p and p[2] >= 0.5]
        early = segments[:segments.index(big)]
        if all(len(s) <= 4 and not any(kind(v) == "N" and not 1900 <= v <= 2100 for k in s for v in rows[k]) and _fit(grid, [numbers[k] for k in s], cols, body) < 0.6 for s in early) and sum(bool(names[i]) for i in filled) >= 0.6 * len(filled):
            skipped += [(numbers[k], cols, "extra heading line") for s in early for k in s]
            segments, main, profile = segments[len(early):], big, body
            again = {n for n, k in Counter(names).items() if n and k > 1}  # "Estimated", "Estimated": the lines below tell them apart
            names = [" ".join([n, *(label(rows[k][i]) for s in early for k in s if kind(rows[k][i]) == "T")]) if n in again else n for i, n in enumerate(names)]
    usual = median(width[k] for k in main)
    table = _new(numbers[head], float(score(head)), names)
    for seg in segments:
        lines = [numbers[k] for k in seg]
        fill = median(width[k] for k in seg)
        if seg is main or lines[0] == numbers[head] + 1 or all(is_total(rows[k]) for k in seg) or (_fit(grid, lines, cols, profile) >= 0.6 and fill >= 0.3 * usual):
            table[3].extend(lines)
        elif (count := sum(not is_total(rows[k]) for k in seg)) >= 5 and fill == 2:
            _add(grid, cols, None, 0.5, [None] * len(cols), lines, [f"A separate small list under the main table (rows {lines[0] + 1}-{lines[-1] + 1}) with no header."], tables, skipped)
        elif count >= 3 and fill >= 3:
            part = _profile(grid, lines, cols)
            pairs = _align(profile, part)
            guess = [names[pairs[i]] if i in pairs else None for i in range(len(cols))]
            _add(grid, cols, None, 0.3, guess, lines, [f"Rows {lines[0] + 1}-{lines[-1] + 1} use a different column order from the table above and have no header. The column names are a guess: check them."], tables, skipped)
        else:
            skipped += [(n, cols, "total row" if is_total([v for v in rows[k] if v is not None]) else "loose cells outside the table") for n, k in zip(lines, seg)]
    _add(grid, cols, *table, tables, skipped)
    return rest, heading


def _sum_rows(grid, cols, lines):
    """Rows whose numbers equal the sum of the rows above (since the last total, or from the top).
    The row must also say 'total' somewhere or have no text at all, so 1, 2, 3, 6 is not taken for a total."""
    found, every, since, count = set(), [0.0] * len(cols), [0.0] * len(cols), 0
    wordy = sum(any(kind(grid[n][c]) == "T" for c in cols) for n in lines) > len(lines) / 2
    for n in lines:
        values = [number(grid[n][c]) or 0 for c in cols]
        texts = [str(grid[n][c]) for c in cols if kind(grid[n][c]) == "T" and number(grid[n][c]) is None]
        dated = any(kind(grid[n][c]) == "D" for c in cols)
        if count >= 3 and not dated and (any(re.search(r"\btotals?\b", t, re.I) for t in texts) and len(texts) <= 2 or (wordy and not texts)):
            filled = [i for i, v in enumerate(values) if v]
            hits = [i for i in filled if any(abs(run[i] - values[i]) <= max(0.01, abs(values[i]) * 1e-6) for run in (since, every))]
            if hits and 2 * len(hits) >= len(filled):
                found.add(n)
                since, count = [0.0] * len(cols), 3
                continue
        every, since, count = [a + v for a, v in zip(every, values)], [a + v for a, v in zip(since, values)], count + 1
    return found


def corrected(grid, merges, header, cols, given, first, last=None):
    """The table an agent or a person described. All rows are 0-based except last, the Excel row it ends on.
    Returns (table or None, rows set aside)."""
    names = _names(grid, header, cols, merges) if header is not None else [None] * len(cols)
    names = [given.get(c, n) for c, n in zip(cols, names)]
    lines = [n for n in range(first, min(last or len(grid), len(grid))) if any(grid[n][c] is not None for c in cols)]
    tables, skipped = [], [(n, cols, "above the table") for n in range(header or 0) if any(grid[n][c] is not None for c in cols)]
    _add(grid, cols, header, 1.0, names, lines, [], tables, skipped)
    for t in tables:
        t.notes += _merged(grid, merges, t, skipped)
    return (tables[0] if tables else None), skipped


def _new(header, confidence, names):
    return [header, confidence, names, [], []]


def _add(grid, cols, header, confidence, names, lines, notes, tables, skipped):
    title = [label(grid[header][c]).lower() if header is not None and grid[header][c] is not None else None for c in cols]
    keep, notes = [], list(notes)
    plain = [n for n in lines if not is_total([grid[n][c] for c in cols])]
    sums = _sum_rows(grid, cols, plain)
    for n in lines:
        cells = [(i, grid[n][c]) for i, c in enumerate(cols) if grid[n][c] is not None]
        if is_total([v for _, v in cells]):
            skipped.append((n, cols, "total row"))
        elif n in sums:
            skipped.append((n, cols, "total row (equals the sum of the rows above)"))
        elif len(cells) > 1 and sum(title[i] == label(v).lower() for i, v in cells) >= 0.6 * len(cells):
            skipped.append((n, cols, "repeated header"))
        else:
            keep.append(n)
            texts = [v for _, v in cells if kind(v) == "T"]
            if len(texts) <= 2 and any(re.search(r"\btotals?\b", v, re.I) for v in texts) and any(number(v) for _, v in cells):
                notes.append(f"Excel row {n + 1} says 'total' but does not match the rows above. It was kept as data: check it.")
    while len(keep) > 3 and len(cols) > 2 and sum(grid[keep[-1]][c] is not None for c in cols) == 1 and len(label(next(grid[keep[-1]][c] for c in cols if grid[keep[-1]][c] is not None))) > 40:
        skipped.append((keep.pop(), cols, "note under the table"))
    used = [i for i, c in enumerate(cols) if names[i] or any(grid[n][c] is not None for n in keep)]
    if keep:
        tables.append(Table(header, confidence, [cols[i] for i in used], [names[i] for i in used], keep, notes))
    else:
        skipped += [(header, cols, "header with no rows")] if header is not None else []

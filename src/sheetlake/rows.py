"""Classify sheet rows as title / header / data / total with a random forest trained on generated messy sheets."""
import random
import re
import unicodedata
from datetime import date, datetime, timedelta

import numpy as np
from sklearn.ensemble import RandomForestClassifier

TOTAL = re.compile(r"^\W*(grand|sub|net)?[\s-]*totals?\b|\btotals?\W*$", re.I)
MONTH = re.compile(r"^(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\W*(\d{2}|\d{4})?$|^(19|20)\d\d$|^q[1-4]\b", re.I)
VOCAB = set("""no sno serial id code ref date day month year time name customer client owner staff employee vendor supplier
address city state branch department phone mobile contact email amount price rate cost total balance paid due tax qty quantity
units size area type category status remarks notes details description particulars narration bank mode invoice bill receipt
order product item start end source gender dob age salary leads spend""".split())
CLASSES = ["title", "header", "data", "total"]


def spaced(s):
    """Punctuation becomes a space. Vowel signs stay: Python's word characters leave out those of Hindi, Telugu and others, which cuts words apart."""
    return "".join(c if c.isalnum() or c == "_" or unicodedata.category(c)[0] == "M" else "" if c in "\u200c\u200d" else " " for c in s)


def blank(v):
    return v is None or (isinstance(v, str) and not v.strip())


def kind(v):
    if blank(v):
        return ""
    if isinstance(v, (date, datetime)):
        return "D"
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return "N"
    return "T"


def shape(v):
    """The pattern of a cell: 'ABC123-02' and 'XY9-14' are both 'A9-9'. A heading rarely has the shape of the values under it."""
    return re.sub(r"[A-Za-z]+", "A", re.sub(r"\d+", "9", str(v).strip())) if kind(v) == "T" else kind(v)


def serial_date(v):
    """Excel stores dates as day numbers; an unformatted date cell shows up as e.g. 46235. Only call this beside real dates."""
    return datetime(1899, 12, 30) + timedelta(days=v) if kind(v) == "N" and 20000 < v < 80000 and float(v).is_integer() else None


def is_period(v):
    return kind(v) == "D" or bool(MONTH.match(str(v).strip()))


def is_total(row):
    texts = [v for v in row if kind(v) == "T"]
    return 0 < len(texts) <= 2 and bool(TOTAL.search(texts[0].strip()))


def features(rows, numbers, picks=None):
    """rows: non-blank rows. numbers: their sheet positions. picks: which rows to describe (default all)."""
    kinds = [[kind(v) for v in r] for r in rows]
    fills = [sum(k != "" for k in ks) for ks in kinds]
    width = max(fills)
    shapes = {}

    def shaped(i):
        if i not in shapes:
            shapes[i] = [shape(v) if v is not None else None for v in rows[i]]
        return shapes[i]
    out = []
    for i in range(len(rows)) if picks is None else picks:
        cells = [(c, v) for c, v in enumerate(rows[i]) if kinds[i][c]]
        n = len(cells)
        texts = [str(v).strip() for c, v in cells if kinds[i][c] == "T"]
        below, above = range(i + 1, min(i + 9, len(rows))), range(max(0, i - 4), i)

        def differs(others):
            pairs = [kinds[i][c] != kinds[j][c] for j in others for c, _ in cells if kinds[j][c]]
            return sum(pairs) / len(pairs) if pairs else 0.5

        used_below = {c for j in below for c, k in enumerate(kinds[j]) if k}
        far = range(i + 1, min(i + 31, len(rows)))
        repeats = sum(any(rows[j][c] == v for j in far) for c, v in cells) / n
        below_len = [len(str(rows[j][c])) for j in below for c, _ in cells if kinds[j][c] == "T"]
        mean_len = sum(map(len, texts)) / len(texts) if texts else 0
        coded = [c for c, _ in cells if shaped(i)[c] != "A" and any(rows[j][c] is not None for j in below)]
        numeric = [v for c, v in cells if kinds[i][c] == "N"]
        out.append([
            n / width, len(texts) / n, sum(kinds[i][c] == "N" for c, _ in cells) / n,
            sum(is_period(v) for _, v in cells) / n, len({str(v).lower() for _, v in cells}) / n,
            min(mean_len, 80) / 80, float(is_total(rows[i])),
            sum(bool(VOCAB & set(re.findall(r"[a-z]+", t.lower()))) for t in texts) / n,
            min(i, 20) / 20, float(i > 0 and numbers[i] - numbers[i - 1] > 1),
            float(i + 1 < len(rows) and numbers[i + 1] - numbers[i] > 1),
            fills[i - 1] / width if i else 0, fills[i + 1] / width if i + 1 < len(rows) else 0,
            differs(below), differs(above), repeats,
            sum(bool(kinds[i][c]) for c in used_below) / len(used_below) if used_below else 0,
            sum(any(ch.isdigit() for ch in t) for t in texts) / n, float(n == 1),
            (mean_len - (sum(below_len) / len(below_len) if below_len else mean_len)) / 40,
            sum(any(shaped(j)[c] == shaped(i)[c] for j in below) for c in coded) / len(coded) if coded else 0,
            len(coded) / n, float(len(numeric) >= 2 and all(a < b for a, b in zip(numeric, numeric[1:]))),
            sum(not any(rows[j][c] is not None for j in far) for c, _ in cells) / n,
            sum(t.endswith(":") for t in texts) / n, min(width, 20) / 20, min(len(rows) - i, 20) / 20,
        ])
    return np.array(out, dtype=float)


# ---------- generated training sheets ----------

def _word(rng):
    return "".join(rng.choice("bcdfgklmnprstv") + rng.choice("aeiou") for _ in range(rng.randint(1, 4)))


def _maker(rng):
    """One column: a function that returns a value for row i."""
    pool = [_word(rng).title() for _ in range(rng.randint(3, 40))]
    start = datetime(rng.randint(2015, 2026), rng.randint(1, 12), rng.randint(1, 28))
    top = 10 ** rng.randint(1, 7)
    return rng.choice([
        lambda i: i + 1,
        lambda i: start + timedelta(days=i * rng.randint(0, 3)),
        lambda i: (start + timedelta(days=i)).strftime("%d.%m.%Y"),
        lambda i: rng.randint(0, top),
        lambda i: round(rng.random() * top, 2),
        lambda i: rng.choice([0, 0, 0, rng.randint(1, top)]),
        lambda i: rng.randint(6 * 10**9, 10**10 - 1),
        lambda i: rng.choice(pool),
        lambda i: rng.choice(pool) + " " + rng.choice(pool),
        lambda i: " ".join(_word(rng) for _ in range(rng.randint(3, 12))),
        lambda i: f"{pool[0][:3].upper()}-{rng.randint(1, 9999)}",
        lambda i: f"{rng.randint(0, 23):02}:{rng.randint(0, 59):02}:00",
        lambda i: rng.choice(["Yes", "No", "N/A", "X", "-"]),
        lambda i: f"{rng.randint(0, 5)}-{rng.randint(0, 5)}",
        lambda i: rng.choice(pool).upper(),
    ])


def fake_sheet(rng, width=None):
    """Rows of one generated sheet with their labels. A blank row has label None."""
    stacked, rows, labels = width is None, [], []
    width = width or rng.choice([1, 2, 2, 3, 3, 4, 5, 6, rng.randint(2, 30), rng.randint(2, 30), rng.randint(7, 30), rng.randint(7, 30)])

    def add(row, label):
        rows.append(row + [None] * (width - len(row)))
        labels.append(label)

    for _ in range(rng.choice([0, 0, 1, 1, 2, 4])):
        title = [None] * rng.randint(0, min(3, width - 1)) + [" ".join(_word(rng) for _ in range(rng.randint(1, 9))).title()]
        add(title, "title")
        for _ in range(rng.choice([0, 0, 1, 3])):
            add([], None)
    if stacked and width > 1 and rng.random() < 0.08:  # a form: labels with values beside them, no heading anywhere
        pairs, colon = rng.randint(1, max(1, width // 2)), rng.choice(["", ":"])
        for i in range(rng.randint(3, 30)):
            row = []
            for _ in range(pairs):
                row += [" ".join(rng.choice([rng.choice(sorted(VOCAB)), _word(rng)]) for _ in range(rng.randint(1, 3))).title() + colon, None if rng.random() < 0.3 else _maker(rng)(i)]
            add(row, "data")
        return rows, labels
    if width > 2 and rng.random() < 0.15:  # a few such lines above a real table
        for i in range(rng.randint(1, 4)):
            add([rng.choice(sorted(VOCAB)).title() + rng.choice(["", ":"]), _maker(rng)(i), *([None, rng.choice(sorted(VOCAB)).title() + ":", _maker(rng)(i)] if width > 5 and rng.random() < 0.4 else [])], "title")
        if rng.random() < 0.6:
            add([], None)
    makers = [_maker(rng) for _ in range(width)]
    vocab, periods = sorted(VOCAB), rng.random() < 0.2
    if rng.random() < 0.8:
        if width > 5 and rng.random() < 0.2:
            add([_word(rng).title() if c % rng.randint(2, 5) == 0 else None for c in range(width)], "title")
        names, style = [], rng.choice([str.title, str.title, str.title, str.upper, str.lower, lambda t: t.upper().replace(" ", "_"), lambda t: t.title().replace(" ", "")])
        counted = rng.randint(1, max(1, width - 2)) if width > 3 and not periods and rng.random() < 0.12 else width  # sizes, ages or years as names
        size = rng.choice([1, 2, 5, 10, 2010, 2020])
        step = 1 if size > 2000 else rng.randint(1, 10)
        for c in range(width):
            if periods and c:
                names.append(datetime(2024 + c // 12, c % 12 + 1, 1) if width % 2 else f"{['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][c % 12]} {2024 + c // 12}")
            elif c >= counted:
                names.append(size + (c - counted) * step)
            else:
                word = rng.choice(vocab) if rng.random() < 0.55 else _word(rng)
                more = ["", "", " " + rng.choice(vocab), " " + _word(rng), f" {rng.randint(1, 9)}", "?", f" ({_word(rng)})", " " + " ".join(rng.sample(vocab, rng.randint(2, 6)))]
                names.append(style(word + rng.choice(more)))
        if periods:
            makers = [makers[0]] + [lambda i: rng.randint(0, 10**5)] * (width - 1)
        add([None if rng.random() < 0.05 else n for n in names], "header")
        for _ in range(rng.choice([0] * 9 + [2])):
            add([], None)
    template = rng.random() < 0.15  # made to be filled in: most columns are still empty
    missing = [1 if c and template and rng.random() < 0.8 else rng.choice([0, 0, 0.05, 0.3, 0.8]) for c in range(width)]
    sections = periods or rng.random() < 0.15  # label-only rows inside the table, common in month-by-month reports
    for i in range(rng.choice([rng.randint(1, 5), rng.randint(3, 45), rng.randint(3, 45), rng.randint(3, 45)])):
        if sections and rng.random() < 0.4:
            add([" ".join(_word(rng) for _ in range(rng.randint(1, 5))).title()], "data")
        row = [None if rng.random() < missing[c] else makers[c](i) for c in range(width)]
        if any(not blank(v) for v in row):
            add(row, "data")
        if rng.random() < 0.03:
            add([], None)
        if rng.random() < 0.03:
            add([rng.choice(["Total", "Sub Total", "Total " + _word(rng)])] + [rng.randint(1, 10**6) for _ in range(width - 1)], "total")
    if rng.random() < 0.4:
        add([rng.choice(["Total", "Grand Total", "TOTAL"])] + [rng.choice([None, rng.randint(1, 10**6)]) for _ in range(width - 1)], "total")
    if stacked and rng.random() < 0.3:  # a second table further down
        more, more_labels = fake_sheet(rng, rng.randint(min(2, width), width))
        for _ in range(rng.randint(1, 3)):
            add([], None)
        for row, label in zip(more, more_labels):
            add(row, label)
    return rows, labels


def train(sheets=1000, seed=7):
    """shortcut: retrained on every start (a few seconds); save the model once real corrected sheets are added to training."""
    rng, xs, ys = random.Random(seed), [], []
    for _ in range(sheets):
        rows, labels = fake_sheet(rng)
        keep = [i for i, r in enumerate(rows) if labels[i] and any(not blank(v) for v in r)]
        data = [k for k, i in enumerate(keep) if labels[i] == "data"]
        dropped = set(rng.sample(data, max(0, len(data) - 12)))
        picks = [k for k in range(len(keep)) if k not in dropped]
        if not picks:
            continue
        xs.append(features([rows[i] for i in keep], keep, picks))
        ys += [labels[keep[k]] for k in picks]
    # n_jobs=1: predictions are tiny, threads only add overhead
    return RandomForestClassifier(120, min_samples_leaf=2, class_weight="balanced_subsample", random_state=seed, n_jobs=1).fit(np.vstack(xs), ys)


def header_scores(model, rows, numbers, picks):
    """How likely each row is the heading. Labels directly on top of the data are one, even if the model calls them a title or a total."""
    kinds = list(model.classes_)
    chance = {k: dict(zip(kinds, map(float, p))) for k, p in zip(picks, model.predict_proba(features(rows, numbers, picks)))}
    fills = [sum(not blank(v) for v in r) for r in rows]
    out = {}
    for k, p in chance.items():
        out[k] = p["header"]
        if period_header(rows[k]):
            out[k] = 0.95
        elif fills[k] >= 2 and k + 1 in chance and chance[k + 1]["data"] >= 0.5 and not any(kind(v) in "ND" for v in rows[k] if not blank(v)):
            below = [fills[j] for j in range(k + 1, min(k + 9, len(rows)))]
            out[k] += (1 - p["data"] - p["header"]) * min(1, fills[k] / (sum(below) / len(below)))
    return out


def period_header(row):
    """Real dates in rising order across the row, e.g. one column per month, or years: 2001, 2002, 2003. Certain enough to not ask the model."""
    years = [v for v in row if kind(v) == "N"]
    if len(years) >= 3 and all(1900 <= v <= 2100 for v in years) and all(b - a == 1 for a, b in zip(years, years[1:])) and sum(not blank(v) for v in row) <= len(years) + 2:
        return True
    dates = [v if kind(v) == "D" else serial_date(v) for v in row if kind(v) == "D" or serial_date(v)]
    dates = [datetime(d.year, d.month, d.day) for d in dates]
    return sum(kind(v) == "D" for v in row) >= 3 and len(dates) >= sum(not blank(v) for v in row) - 2 and all(a < b for a, b in zip(dates, dates[1:]))

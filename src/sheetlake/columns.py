"""Work out each column's type from the whole column, and the columns that are really values (months, staff, accounts)."""
import math
import re
from collections import Counter
from datetime import date, datetime, time

import numpy as np

from .rows import is_period, kind, serial_date

NULLS = {"-", "--", "na", "n/a", "nil", "null", "none", "#n/a", "#ref!", "#div/0!", "#value!"}
NUMBER = re.compile(r"^[-+(]?\s*(?:₹|rs\.?|inr|\$|€|£)?\s*([-+]?(?:\d+|\d{1,3}(?:,\d{2,3})*,\d{3})(?:\.\d+)?)\s*(lakhs?|lacs?|crores?)?\s*(?:/-)?\)?$", re.I)
SHORT = re.compile(r"^\W*\d[\d.,]*\s*(k|l|m|cr|mn)\.?$", re.I)  # could be 10,000 or 10 kg, 5 lakh or 5 litres, crore or credit
LIST = re.compile(r"^\W*\d+(?:\s*,\s*\d+)+\W*$")
DATE = re.compile(r"^(\d{1,4})[./-]+(\d{1,2})[./-]+(\d{1,4})$")
TEXT_DATE = re.compile(r"^(\d{1,2})[\s-]+([a-z]{3})[a-z]*[\s,-]+(\d{4}|\d{2})$", re.I)
MONTHS = {m: i for i, m in enumerate("jan feb mar apr may jun jul aug sep oct nov dec".split(), 1)}
PHONE = re.compile(r"^(?:\+?91|0)?([6-9]\d{9})$")
EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
BOOL = {"yes": True, "no": False, "true": True, "false": False, "y": True, "n": False}
ENOUGH = 0.8  # share of values that must fit before a column gets that type


def clean(v):
    """The value as text, without Excel's trailing .0 on whole numbers."""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    return re.sub(r"\s+", " ", str(v)).strip()


def number(v):
    if kind(v) == "N":
        return float(v) if math.isfinite(v) else None
    m = NUMBER.match(str(v).strip()) if kind(v) == "T" else None
    if not m or re.match(r"^0\d", m[1]):  # 00123 is a code, not a number
        return None
    n = float(m[1].replace(",", ""))
    if m[2]:
        n = round(n * (10**7 if m[2][0] in "cC" else 10**5), 2)
    return -n if str(v).strip().startswith(("(", "-")) and n > 0 else n


def day(v, month_first=False):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    try:
        if m := TEXT_DATE.match(s):
            return date(int(m[3]) + (2000 if len(m[3]) == 2 else 0), MONTHS.get(m[2].lower(), 0), int(m[1]))
        if m := DATE.match(s):
            a, b, c = map(int, m.groups())
            if len(m[1]) == 4:
                return date(a, b, c)
            if len(m[3]) in (2, 4):
                return date(c + (2000 if len(m[3]) == 2 else 0), a if month_first else b, b if month_first else a)
    except ValueError:
        pass
    return None


def phone(v):
    if kind(v) == "D" or re.fullmatch(r"-.*|\d+\.\d+", clean(v)):  # -602190.7091 is an amount
        return None
    m = PHONE.match(re.sub(r"[\s().-]", "", clean(v)))
    return m[1] if m else None


def wilson(hits, n):
    """Lower bound of the hit rate, so 5 of 5 counts for less than 500 of 500."""
    p, z = hits / n, 1.96
    return (p + z * z / (2 * n) - z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))) / (1 + z * z / n)


def infer(values):
    """Returns dict(type, confidence, values, misfits [(position, original)], note). Misfits become NULL plus a rescue entry."""
    present = [(i, v) for i, v in enumerate(values) if v is not None and clean(v).lower() not in NULLS]
    if not present:
        return dict(type="empty", confidence=1.0, values=[None if v is None else clean(v) for v in values], misfits=[], note="")
    note, month_first = "", False
    texts = [m for _, v in present if kind(v) == "T" and (m := DATE.match(str(v).strip())) and len(m[1]) < 4]
    if texts:
        first, second = any(int(m[1]) > 12 for m in texts), any(int(m[2]) > 12 for m in texts)
        month_first = second and not first
        if not first and not second:
            note = "Day and month order is unclear; read as day first."
        elif first and second:
            note = "Mixes day-first and month-first dates."
    mostly_dates = sum(kind(v) == "D" for _, v in present) > len(present) / 2
    tests = [("phone", phone), ("date", lambda v: day((serial_date(v) if mostly_dates else None) or v, month_first)), ("number", number),
             ("email", lambda v: clean(v).lower() if EMAIL.match(clean(v)) else None), ("boolean", lambda v: BOOL.get(clean(v).lower()))]
    commas = [v for _, v in present if kind(v) == "T" and LIST.match(str(v))]
    broken = sum(number(v) is None for v in commas)
    if broken >= 2 and broken * 3 >= len(commas):  # "60,61" is two plots, so "125,126" beside it is not 125126
        tests = [t for t in tests if t[0] != "number"]
    for name, parse in tests:
        done = [(i, parse(v)) for i, v in present]
        hits = sum(p is not None for _, p in done)
        if hits / len(present) >= ENOUGH:
            out = [None] * len(values)
            for i, p in done:
                out[i] = p
            if name == "number":
                name = "integer" if all(p is None or (p.is_integer() and abs(p) < 2**63) for p in out) else "decimal"
                out = [int(p) if p is not None and name == "integer" else p for p in out]
            if name == "date" and any(isinstance(v, datetime) and v.time() != time() for _, v in present):
                name = "datetime"  # the time of day is data too
                out = [None if p is None else values[i] if isinstance(values[i], datetime) else datetime(p.year, p.month, p.day) for i, p in enumerate(out)]
            return dict(type=name, confidence=wilson(hits, len(present)), values=out, misfits=[(i, clean(values[i])) for i, p in done if p is None], note=note)
    kinds = Counter(map(kind, (v for _, v in present)))
    mixed = "" if kinds.most_common(1)[0][1] / len(present) > 0.95 else "Mixes text with numbers or dates; kept as text."
    return dict(type="text", confidence=wilson(len(present), len(present)), values=[None if v is None else clean(v) for v in values], misfits=[], note=mixed)


def is_serial(col):
    v = [x for x in col["values"] if x is not None]
    return col["type"] == "integer" and len(v) > 4 and sum(b - a == 1 for a, b in zip(v, v[1:])) / (len(v) - 1) > 0.9


def _adds_up(total, parts):
    return abs(sum(parts) - total) <= max(0.5, abs(total) * 0.001)


def spread_columns(names, cols):
    """Find columns that are really values. Returns (positions, kind, total position, why, rows that do not add up) or None."""
    numeric = [c["type"] in ("integer", "decimal", "empty") for c in cols]
    periods = [i for i, n in enumerate(names) if n and is_period(day(n) or n) and numeric[i]]
    if len(periods) >= 3:
        return periods, "period", None, f"{len(periods)} column names are dates or months", []
    best = None
    amounts = np.array([[v if isinstance(v, (int, float)) else 0 for v in c["values"]] for c in cols], float).T  # a column of "N/A" holds text
    for t, col in enumerate(cols):
        if col["type"] not in ("integer", "decimal") or is_serial(col) or not names[t]:
            continue
        rows = amounts[:, t] != 0
        # the total must be filled in most rows, or a rarely used column could pass by luck
        if rows.sum() < max(5, len(rows) / 2):
            continue
        total = amounts[rows, t][:, None]
        for side in (range(t + 1, len(cols)), range(t - 1, -1, -1)):
            run = [i for i in side if numeric[i] and names[i] and not is_serial(cols[i])]
            if len(run) < 3:
                continue
            active = np.cumsum(amounts[:, run].any(axis=0))
            share = (abs(np.cumsum(amounts[np.ix_(rows, run)], axis=1) - total) <= np.maximum(0.5, abs(total) * 0.001)).mean(axis=0)
            for size in range(len(run), 2, -1):  # longest run first
                if active[size - 1] < 3 or (best and best[3] >= active[size - 1]):
                    break
                if share[size - 1] >= 0.8:
                    best = (sorted(run[:size]), t, float(share[size - 1]), int(active[size - 1]))
                    break
    if best:
        wrong = [r for r, v in enumerate(cols[best[1]]["values"]) if not _adds_up(v or 0, amounts[r, best[0]])]
        return best[0], "category", best[1], f"they add up to '{names[best[1]]}' in {best[2]:.1%} of rows", wrong
    return None

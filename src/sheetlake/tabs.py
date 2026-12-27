"""What the tabs of one workbook are for, and which belong together. It only asks: two branches can look alike and still be two lists."""
import hashlib
import json
from collections import defaultdict

from .columns import day, number
from .engine import q, slug
from .lake import named, undated
from .relate import ALIASES, name_similarity

NUMBERS, DATES = {"integer", "decimal"}, {"date", "datetime"}
SMALL = 60  # a summary, a form or a list of choices has at most this many rows


def match_columns(a, b, spread=()):
    """Columns of two tabs that hold the same thing: {name in b: name in a}, or None when the tabs are different lists.
    a, b: [(name, type)] in sheet order. A tab without a heading is matched by the order and kinds of its columns. Where there are headings,
    their place says nothing: an incentive may stand where the other tab has a payment. Amounts and dates need nearly the same name."""
    alike = lambda x, y: x == y or "empty" in (x, y) or {x, y} <= NUMBERS or {x, y} <= DATES
    if not named(n for n, _ in b):
        same = len(a) == len(b) >= 3 and len({t for _, t in a}) >= 2 and all(alike(x, y) for (_, x), (_, y) in zip(a, b))
        return {y: x for (x, _), (y, _) in zip(a, b)} if same else None
    a, b = ([c for c in side if c[0] not in spread] for side in (a, b))
    big = max(len(a), len(b))
    if min(len(a), len(b)) < 2 or (big < 3 and {n for n, _ in a} != {n for n, _ in b}):
        return None
    sim, _ = name_similarity([n for n, _ in a + b], ALIASES)
    scored = sorted((x != y, -sim[i, len(a) + j], x, y) for i, (x, s) in enumerate(a) for j, (y, t) in enumerate(b)
                    if x == y or (alike(s, t) and sim[i, len(a) + j] >= (0.5 if s == t == "text" else 0.8)))
    found = {}
    for _, _, x, y in scored:
        if y not in found and x not in found.values():
            found[y] = x
    return found if len(found) >= 0.7 * big else None


def sense(lake):
    """Questions about tabs, in the form of issues: kind 'tabs' (one list over several tabs) or 'role' (a summary, choices, notes or forms)."""
    sets = {d["name"]: d | {k: json.loads(d[k]) for k in ("fields", "spread")} for d in lake.rows("SELECT * FROM datasets")}
    size = {r["dataset"]: r["n"] for r in lake.rows("SELECT dataset, count(*) AS n FROM records WHERE NOT deleted GROUP BY dataset")}
    tab_fields = lake.tab_fields()
    files, out, asked, sums = defaultdict(list), [], [], {}
    for p in lake.rows("SELECT p.*, f.name AS file FROM places p JOIN files f USING (file_id) ORDER BY f.modified DESC, f.file_id, p.rowid"):
        if p["dataset"] in sets and p["dataset"] not in {o["dataset"] for o in files[p["file_id"]]}:
            files[p["file_id"]].append(p | dict(names=json.loads(p["names"])))
    several = defaultdict(list)
    for r in lake.rows("""SELECT DISTINCT s.file_id, r.dataset, r.excel_sheet AS sheet FROM records r JOIN sightings s ON s.lake_id = r.lake_id AND s.sheet = r.excel_sheet
                          WHERE NOT r.deleted ORDER BY ALL"""):
        several[r["file_id"], r["dataset"]].append(r["sheet"].strip())

    def issue(kind, names, p, problem, **more):
        if not any(set(names) <= old for old in asked):  # an older file asks nothing new
            asked.append(set(names))
            out.append(dict(id=hashlib.sha256("|".join([kind, *sorted(names)]).encode()).hexdigest()[:12], kind=kind, dataset=names[0], datasets=names, file=p["file"], problem=problem, **more))

    for places in files.values():
        columns = {p["dataset"]: [(n, sets[p["dataset"]]["fields"][n]) for n in p["names"] if n in sets[p["dataset"]]["fields"]] for p in places}
        groups = []
        for p in places:
            for g in groups:
                lead = g["places"][0]["dataset"]
                if p["sheet"] not in {o["sheet"] for o in g["places"]} and (found := match_columns(columns[lead], columns[p["dataset"]], {*sets[lead]["spread"], *sets[p["dataset"]]["spread"]})) is not None:
                    g["places"].append(p)
                    if renamed := {y: x for y, x in found.items() if x != y}:
                        g["names"][p["dataset"]] = renamed
                    g["extra"] += [f"{n} ({p['sheet'].strip()})" for n, _ in columns[p["dataset"]] if n not in found and n not in sets[p["dataset"]]["spread"]]
                    break
            else:
                if named(p["names"]):
                    groups.append(dict(places=[p], names={}, extra=[]))
        for g in groups:
            lead = g["places"][0]
            name, members = lead["dataset"], [p["dataset"] for p in g["places"]]
            tabs = list(dict.fromkeys(t for p in g["places"] for t in several.get((p["file_id"], p["dataset"]), [p["sheet"].strip()])))
            dated = DATES & set(sets[name]["fields"].values())
            if len(members) == 1 and (len(tabs) < 2 or dated or name in tab_fields):
                continue
            field = tab_fields.get(name) or ("month" if not any(undated(t) for t in tabs) else "tab_name")
            suggest = dict(tab_field=field if name in tab_fields or field not in sets[name]["fields"] else "from_tab")
            problem = f"{len(tabs)} tabs have the same columns: {_list(tabs)}. "
            if len(members) == 1:
                problem += "They were read as one list, but nothing in a record says which tab it came from. Name a field for that."
            else:
                problem += "Are they one list split over tabs, or different lists?"
                bare = [p["sheet"].strip() for p in g["places"] if not named(p["names"])]
                if g["names"]:
                    suggest["names"] = g["names"]
                    problem += " Some headings differ: see names in suggest." if len(bare) < len(g["names"]) else ""
                if g["extra"]:
                    problem += f" No match for {_list(g['extra'])}: kept as separate fields."
                if bare:
                    problem += f" No heading on {_list(bare)}: the names come from the order of the columns."
            issue("tabs", members, lead, problem, suggest=suggest)

        grouped = {p["dataset"] for g in groups if len(g["places"]) > 1 for p in g["places"]}
        alone = [p for p in places if p["dataset"] not in grouped and 0 < size.get(p["dataset"], 0) <= SMALL]
        forms = _forms(lake, alone, columns)
        for group in forms:
            issue("role", [p["dataset"] for p in group], group[0], f"{len(group)} tabs have the same labels on the left: {_list([p['sheet'].strip() for p in group])}. "
                  "They look like one form per tab. Forms are not turned into records yet.", role="forms")
        for p in alone:
            d = p["dataset"]
            if sets[d]["needs_check"] or any(p in group for group in forms):
                continue
            tab = p["sheet"].strip()
            if role := _choices(lake, d, columns[d]):
                issue("role", [d], p, f"The tab {tab} looks like {role}, not records.", role=role)
            elif source := _summary(lake, d, columns[d], [o["dataset"] for o in places if size.get(o["dataset"], 0) > size[d]], sets, sums):
                issue("role", [d], p, f"The numbers on the tab {tab} are totals of {source}. As records they would be counted twice.", role="a summary")
    return out


def _list(names):
    names = names[:12] + ([f"{len(names) - 12} more"] if len(names) > 12 else [])
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def _values(lake, dataset, columns):
    rows = [json.loads(r["data"]) for r in lake.rows("SELECT data FROM records WHERE dataset = ? AND NOT deleted ORDER BY excel_row", [dataset])]
    return [[r.get(n) for r in rows] for n, _ in columns]


def _forms(lake, places, columns):
    """Tabs with the same labels in their first column, and a mix of names, dates and numbers beside them. Two tabs about the same IDs have
    one kind of value in a column. The engine takes a form's first line for a heading, so that is a label too."""
    groups = []
    for p in places:
        cols = columns[p["dataset"]]
        if len(cols) != 2 or {t for _, t in cols} != {"text"}:
            continue
        left, right = _values(lake, p["dataset"], cols)
        if len({"number" if number(v) is not None else "date" if day(v) else "text" for v in right if v is not None}) < 2:
            continue
        labels = {slug(v) for v in left if v is not None} | named([cols[0][0]])
        for g in groups:
            if len(labels & g["labels"]) >= 0.6 * len(labels | g["labels"]) and p["sheet"] not in {o["sheet"] for o in g["places"]}:
                g["places"].append(p)
                break
        else:
            if len(labels) >= 3:
                groups.append(dict(labels=labels, places=[p]))
    return [g["places"] for g in groups if len(g["places"]) > 1]


def _choices(lake, dataset, columns):
    """Lists for dropdowns: every column filled from the top without a gap, never the same value twice, and of different lengths."""
    if not columns or DATES & {t for _, t in columns}:
        return None
    if len(columns) == 1:
        return "notes or a list of choices" if columns[0][1] == "text" else None
    values = _values(lake, dataset, columns)
    filled = [[v for v in c if v is not None] for c in values]
    tidy = all(f and c[:len(f)] == f and len(set(map(str, f))) == len(f) for c, f in zip(values, filled))
    return "lists of choices" if tidy and 2 * sum(len(f) < len(values[0]) for f in filled) >= len(filled) else None


def _summary(lake, dataset, columns, others, sets, sums):
    """The dataset whose totals (per tab, per month or per value of a text column) are the numbers on this tab."""
    numbers = {round(v) for (_, t), c in zip(columns, _values(lake, dataset, columns)) if t in NUMBERS for v in c if v is not None and abs(v) >= 10}
    if len(numbers) < 2:
        return None
    for o in others:
        if o not in sums:
            fields = sets[o]["fields"]
            amounts = [f for f, t in fields.items() if t in NUMBERS]
            by = ["_tab", *[q(f) for f, t in fields.items() if t == "text"][:12], *(f"date_trunc('month', {q(f)})" for f, t in fields.items() if t in DATES)]
            found = lake.rows(f"SELECT {', '.join(f'sum({q(f)}) AS {q(f)}' for f in amounts)} FROM data.{q(o)} JOIN (SELECT lake_id AS _id, excel_sheet AS _tab FROM records WHERE dataset = ?) ON lake_id = _id "
                              f"GROUP BY GROUPING SETS ((), {', '.join(f'({b})' for b in by)}) HAVING count(*) > 1", [o]) if amounts else []
            sums[o] = {round(v) for r in found for v in r.values() if v is not None}
        if len(hits := numbers & sums[o]) >= 2 and len(hits) >= 0.6 * len(numbers):
            return o
    return None

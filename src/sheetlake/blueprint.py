"""What the lake holds, described without showing any real record: for whoever designs an app's database."""
import json
import random
import re
from datetime import date, timedelta

from .lake import named
from .relate import name_similarity

FIRST = "Asha Ravi Meena Kiran Farah John Lakshmi Imran Divya Arjun".split()
LAST = "Example Sample Demo Test Placeholder".split()


def fake(field, i, r):
    kind, name = field["type"], field["name"]
    if kind == "empty":
        return None
    if kind == "email":
        return f"person{i + 1}@example.com"
    if kind == "phone":
        return f"70000{i:05d}"
    if kind == "integer":
        return i + 1 if field["unique"] else r.randint(1, 500)
    if kind == "decimal":
        return round(r.uniform(1, 50000), 2)
    if kind == "boolean":
        return r.random() < 0.5
    if kind == "datetime":
        return f"{date(2025, 1, 1) + timedelta(r.randint(0, 600))}T{r.randint(8, 19):02d}:30:00"
    if kind == "date":
        return (date(2025, 1, 1) + timedelta(r.randint(0, 600))).isoformat()
    if re.search(r"name|customer|owner|staff|person", name):
        return f"{r.choice(FIRST)} {r.choice(LAST)} {i + 1}"
    return f"{name.replace('_', ' ')} {i + 1 if field['unique'] else r.randint(1, max(1, min(field['distinct'], 8)))}"


def find_links(fields, shared):
    """shared: (dataset, field, other dataset, other field, number of values in common)."""
    by = {(f["dataset"], f["name"]): f for f in fields}
    names = sorted({f["name"] for f in fields})
    if len(names) < 2 or not shared:
        return []
    alike, _ = name_similarity(names, {})
    at, out = {n: i for i, n in enumerate(names)}, {}
    for a, x, b, y, n in shared:
        child, parent = by[a, x], by[b, y]
        near = 1.0 if x == y else float(alike[at[x], at[y]])
        inside = n / child["distinct"]
        numbers = "integer" in (child["type"], parent["type"])  # small whole numbers overlap by chance
        if not parent["unique"] or inside < (0.3 if near >= 0.8 else 0.6) or (numbers and near < 0.5):
            continue
        back = out.get((b, y, a, x))
        if back and back["inside"] >= inside:
            continue
        out.pop((b, y, a, x), None)
        out[a, x, b, y] = dict(dataset=a, field=x, to_dataset=b, to_field=y, inside=round(inside, 3))
    return sorted(out.values(), key=lambda v: -v["inside"])


def build(lake, rows=3):
    with lake.lock:
        sets = {d["name"]: d for d in lake.catalog()}
        lake.con.execute("""CREATE OR REPLACE TEMP TABLE vals AS SELECT dataset, e.key AS field, lower(trim(e.value->>'$')) AS v, count(*) AS n
            FROM records, json_each(data) e WHERE NOT deleted AND e.key <> '_rescued' AND e.value->>'$' IS NOT NULL GROUP BY ALL""")
        stats = {(s["dataset"], s["field"]): s for s in lake.rows("SELECT dataset, field, count(*) AS d, sum(n)::BIGINT AS n FROM vals GROUP BY ALL")}
        fields = []
        for d in sets.values():
            # Column names that are really values (months, staff, accounts) can name people, so only their number is shown.
            hidden = set(json.loads(lake.rows("SELECT spread FROM datasets WHERE name = ?", [d["name"]])[0]["spread"]))
            if d["needs_check"]:  # a guessed header may be a row of real data
                hidden |= {f["name"] for f in d["fields"] if named([f["name"]])}
            d["fields"] = [f for f in d["fields"] if f["name"] not in hidden]
            d["hidden_columns"] = len(hidden)
            for f in d["fields"]:
                s = stats.get((d["name"], f["name"]), dict(d=0, n=0))
                f |= dict(distinct=s["d"], unique=s["d"] >= 5 and s["d"] >= 0.9 * s["n"])
                fields.append(f | dict(dataset=d["name"]))
        usable = [(f["dataset"], f["name"]) for f in fields if f["type"] in ("text", "integer", "phone", "email") and f["distinct"] >= 5 and (f["type"] != "integer" or re.search(r"(^|_)(no|id|code|num|number|key|ref)(_|$)", f["name"])) and not re.fullmatch(r"s_?l?_?no|sno|sr_?no|no|column_.*", f["name"])]
        lake.con.execute("CREATE OR REPLACE TEMP TABLE usable (dataset VARCHAR, field VARCHAR)")
        if usable:
            lake.con.executemany("INSERT INTO usable VALUES (?, ?)", usable)
        shared = lake.con.execute("""WITH k AS (SELECT dataset, field, v FROM vals SEMI JOIN usable USING (dataset, field) WHERE v NOT IN ('', '0'))
            SELECT a.dataset, a.field, b.dataset, b.field, count(*) FROM k a JOIN k b USING (v) WHERE a.dataset <> b.dataset GROUP BY ALL""").fetchall()
        lake.con.execute("DROP TABLE vals; DROP TABLE usable")
    links = find_links(fields, shared)
    r, out = random.Random(1), []
    for d in sets.values():
        fakes = [{f["name"]: fake(f, i, r) for f in d["fields"]} for i in range(rows)]
        out.append(dict(name=d["name"], records=d["records"], needs_check=d["needs_check"], hidden_columns=d["hidden_columns"], fields=d["fields"], fake_rows=fakes))
    made = {d["name"]: d["fake_rows"] for d in out}
    for x in reversed(links):  # linked fields share made-up values, so joins can be tried out
        for row in made[x["dataset"]]:
            row[x["field"]] = r.choice(made[x["to_dataset"]])[x["to_field"]] if rows else None
    return dict(datasets=out, links=links)

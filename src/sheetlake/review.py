"""Problems the engine could not settle alone: listed with evidence, fixed by an agent when that is clear, flagged to a person when not."""
import hashlib
import json
import os
import re
import urllib.request
from collections import Counter, defaultdict

import pyarrow as pa

from .columns import clean
from .engine import letter, q, slug
from .lake import LakeError, dumps, named, now, widen
from .tables import corrected, read_workbook
from .tabs import sense

EXACT = {"integer", "decimal", "date", "datetime", "phone", "email"}  # an agent may not choose between two of these


class Preview(Exception):
    pass


def short_id(*parts):
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:12]


def column(text):
    n = 0
    for ch in str(text).upper():
        if not "A" <= ch <= "Z":
            raise LakeError(422, f"'{text}' is not a column letter.")
        n = n * 26 + ord(ch) - 64
    return n - 1


def find(lake):
    """Every problem in the lake right now."""
    out = []
    for f in lake.rows("SELECT file_id, name, summary FROM files WHERE status = 'failed'"):
        out.append(dict(id=short_id("file", f["file_id"]), kind="file", file=f["name"], problem=json.loads(f["summary"])["error"]))
    sets = [d | {k: json.loads(d[k]) for k in ("fields", "spread", "sheets", "notes")} for d in lake.rows("SELECT * FROM datasets ORDER BY name")]
    size = {r["dataset"]: r["n"] for r in lake.rows("SELECT dataset, count(*) AS n FROM records WHERE NOT deleted GROUP BY dataset")}
    home = {}
    for p in lake.rows("SELECT p.dataset, f.name, p.sheet FROM places p JOIN files f USING (file_id) ORDER BY f.modified DESC, p.first_row"):
        home.setdefault(p["dataset"], f"{p['name']} / {p['sheet']}")
    out += sense(lake)
    for d in sorted(sets, key=lambda d: (home.get(d["name"], ""), d["name"])):
        if d["needs_check"]:
            out.append(dict(id=short_id("table", d["name"]), kind="table", dataset=d["name"], sheet=home.get(d["name"], ""), records=size.get(d["name"], 0),
                            problem=" ".join(d["notes"]) or "The heading row is a guess."))
    files = defaultdict(set)
    for p in lake.rows("SELECT DISTINCT dataset, file_id FROM places"):
        files[p["dataset"]].add(p["file_id"])
    for i, a in enumerate(sets):
        mine, best = named(a["fields"]) - set(a["spread"]), None
        for b in sets[:i]:
            theirs = named(b["fields"]) - set(b["spread"])
            if set(a["sheets"]) & set(b["sheets"]) and not files[a["name"]] & files[b["name"]] and mine and theirs:
                shared = len(mine & theirs) / min(len(mine), len(theirs))
                if shared >= 0.5 and (best is None or shared > best[0]):
                    best = (shared, b["name"])
        if best:
            out.append(dict(id=short_id("same", a["name"], best[1]), kind="same", dataset=a["name"], other=best[1],
                            problem=f"Both come from a tab with the same name and share {best[0]:.0%} of their columns. If they are versions of one sheet, the data is counted twice."))
    for c in lake.rows("""SELECT c.dataset, field, c.file_id, any_value(f.name) AS file, count(*) AS n, any_value(excel_value) AS why FROM conflicts c LEFT JOIN files f USING (file_id)
                          WHERE resolved_at IS NULL GROUP BY c.dataset, field, c.file_id ORDER BY ALL"""):
        row = c["field"] == "_row"
        out.append(dict(id=short_id("values", c["dataset"], c["field"], c["file_id"]), kind="rows" if row else "values", dataset=c["dataset"], field=c["field"], file=c["file"], count=c["n"],
                        problem=f"{c['n']} rows are {json.loads(c['why'])}." if row else f"{c['n']} values were edited in the app and also changed in a newer Excel."))
    notes = {n["id"]: n for n in lake.rows("SELECT * FROM issue_notes")}
    for x in out:
        n = notes.get(x["id"])
        x["status"] = n["status"] if n else "open"
        if n:
            x |= dict(by=n["actor"], at=n["at_time"], note=n["note"])
    here = {x["id"] for x in out}
    out += [dict(id=i, kind="question", problem=n["note"], status=n["status"], by=n["actor"], at=n["at_time"]) for i, n in notes.items() if i not in here and n["status"] == "flagged"]
    return out


def listed(lake, status="open"):
    if status not in ("open", "flagged", "closed", "all"):
        raise LakeError(422, "status is open, flagged, closed or all.")
    with lake.lock:
        found = find(lake)
        columns = {d["name"]: frozenset(named(json.loads(d["fields"]))) for d in lake.rows("SELECT name, fields FROM datasets")}
    out, first = [], {}
    for x in found:
        if status not in ("all", x["status"]):
            continue
        if x["kind"] == "table":  # one sheet is one piece of work, and so are the tabs of one file with the same columns
            same = [(x["sheet"], x["status"])] + ([(x["sheet"].rsplit(" / ", 1)[0], x["status"], c)] if (c := columns[x["dataset"]]) else [])
            lead = next((first[k] for k in same if k in first), None)
            for k in same:
                first.setdefault(k, lead or x)
            if lead:
                lead.setdefault("also", []).append({k: x[k] for k in ("id", "dataset", "sheet", "records", "problem")})
                continue
        out.append(x)
    return dict(counts=dict(Counter(x["status"] for x in found)), issues=out)


def one(lake, issue_id):
    x = next((x for x in find(lake) if x["id"] == issue_id), None)
    if not x:
        raise LakeError(404, "No such issue. It may be fixed already.")
    return x


def sheet_of(lake, place):
    path = next((lake.folder / "files").glob(place["file_id"] + ".*"), None)
    if not path:
        raise LakeError(409, "The original Excel file was deleted, so this cannot be read again.")
    return next((grid, merges) for name, grid, merges in read_workbook(path) if name == place["sheet"])


def places(lake, dataset):
    found = lake.rows("SELECT p.*, f.name AS file, f.modified FROM places p JOIN files f USING (file_id) WHERE dataset = ? ORDER BY f.modified DESC, first_row", [dataset])
    if not found:
        raise LakeError(409, "This dataset has no Excel sheet behind it.")
    return [p | dict(columns=json.loads(p["columns"]), names=json.loads(p["names"])) for p in found]


def raw(lake, place, start, count):
    grid, _ = sheet_of(lake, place)
    out = []
    for n in range(max(0, start - 1), len(grid)):
        cells = {letter(c): clean(v)[:80] for c, v in enumerate(grid[n][:60]) if v is not None}
        if cells:
            out.append(dict(row=n + 1, cells=cells))
        if len(out) == count:
            break
    return out


def show(lake, issue_id, start=None, count=15):
    """One problem with its evidence. The Excel rows begin a little above the table, unless start is given."""
    with lake.lock:
        x = one(lake, issue_id)
        evidence = []
        for name in x["datasets"][:6] if "datasets" in x else [x[k] for k in ("dataset", "other") if k in x] if x["kind"] in ("table", "same") else []:
            all_places = places(lake, name)
            p = all_places[0]
            rows = lake.rows("SELECT data FROM records WHERE dataset = ? AND NOT deleted ORDER BY excel_row LIMIT 3", [name])
            evidence.append(dict(dataset=name, file=p["file"], sheet=p["sheet"], heading_row=p["header_row"], first_row=p["first_row"], last_row=p["last_row"],
                                 columns={letter(c): n for c, n in zip(p["columns"], p["names"])}, also_in=[f"{o['file']} / {o['sheet']}" for o in all_places[1:6]],
                                 same_sheet=[dict(dataset=o["dataset"], columns=f"{letter(min(json.loads(o['columns'])))}:{letter(max(json.loads(o['columns'])))}", heading_row=o["header_row"], first_row=o["first_row"], last_row=o["last_row"])
                                             for o in lake.rows("SELECT * FROM places WHERE file_id = ? AND sheet = ? AND dataset <> ? ORDER BY first_row", [p["file_id"], p["sheet"], name])],
                                 read_as=[json.loads(r["data"]) for r in rows], excel_rows=raw(lake, p, start or max(1, (p["header_row"] or p["first_row"]) - 4), count)))
        if x["kind"] in ("values", "rows"):
            for c in lake.rows("""SELECT c.app_value, c.excel_value, r.data FROM conflicts c JOIN records r USING (lake_id)
                                  WHERE c.resolved_at IS NULL AND c.dataset = ? AND c.field = ? AND c.file_id IN (SELECT file_id FROM files WHERE name = ?) LIMIT 5""", [x["dataset"], x["field"], x["file"]]):
                evidence.append(dict(app_value=json.loads(c["app_value"]), excel_value=json.loads(c["excel_value"]), record=json.loads(c["data"])))
    return x | dict(evidence=evidence)


def note(lake, issue, status, actor, text):
    lake.con.execute("DELETE FROM issue_notes WHERE id = ?", [issue["id"]])
    lake._bulk("issue_notes", [dict(id=issue["id"], status=status, actor=actor, at_time=now(), note=text)])


def close(lake, issue_id, why, actor, also=()):
    """The engine was right, or the two datasets really are different."""
    with lake._transaction():
        for x in [one(lake, i) for i in dict.fromkeys([issue_id, *also])]:
            if x["kind"] not in ("table", "same", "tabs", "role", "question"):
                raise LakeError(409, "Only a table, datasets that look alike, a tab's role or a question can be closed. Fix this one, or flag it.")
            if x["kind"] == "table":
                lake.con.execute("UPDATE datasets SET needs_check = FALSE WHERE name = ?", [x["dataset"]])
            note(lake, x, "closed", actor, why)
    return dict(id=issue_id, status="closed")


def flag(lake, issue_id, question, actor, also=()):
    with lake._transaction():
        group = [one(lake, i) for i in dict.fromkeys([issue_id, *also])]
        for x in group:
            note(lake, x, "flagged", actor, question)
        x = group[0]
    return told(x, issue_id, question)


def told(x, issue_id, question):
    return dict(id=issue_id, status="flagged", alerted=alert(f"SheetLake, {x.get('dataset') or x.get('file')}: {question} (issue {issue_id})"))


def alert(text):
    """Tell the people who run the server, if they gave an address. Slack, Teams and similar accept this shape."""
    url = os.environ.get("LAKE_ALERT_URL")
    if not url:
        return False
    try:
        with urllib.request.urlopen(urllib.request.Request(url, json.dumps({"text": text}).encode(), {"Content-Type": "application/json"}), timeout=5):
            return True
    except (OSError, ValueError):
        return False  # the flag itself is saved; the answer says that nobody was alerted


def fix(lake, issue_id, change, actor, person):
    try:
        with lake._transaction():
            x = one(lake, issue_id)
            question = change.pop("question", None)
            if x["kind"] != "tabs" and any(isinstance(v, dict) for v in (change.get("names") or {}).values()):
                raise LakeError(422, "Each name must be text here. Only tabs take names per dataset.")
            if x["kind"] == "table" and change.get("not_a_table"):
                result = set_aside(lake, x, change, actor)
            elif x["kind"] == "table":
                result = fix_table(lake, x, change, actor)
            elif x["kind"] == "same":
                result = join(lake, x, change, actor)
            elif x["kind"] == "tabs":
                result = join_tabs(lake, x, change, actor)
            elif x["kind"] == "role":
                result = put_aside(lake, x, change, actor)
            elif x["kind"] in ("file", "question"):
                raise LakeError(409, "This needs a person.")
            else:
                result = settle(lake, x, change, actor, person)
            if change.get("preview"):
                raise Preview
            if question:
                asked = short_id("question", issue_id, str(now()))
                note(lake, dict(id=asked), "flagged", actor, question)
    except Preview:
        return dict(preview=True, **result)
    if question:
        result["question"] = told(x, asked, question)
    return dict(preview=False, **result)


def settle(lake, x, change, actor, person):
    keep = change.get("keep")
    if keep not in ("app", "excel"):
        raise LakeError(422, "Send keep: 'app' or 'excel'.")
    if not person and (x["kind"] == "rows" or lake._dataset(x["dataset"])["fields"].get(x["field"]) in EXACT):
        raise LakeError(403, "Choosing between rows, amounts, dates or contact details needs a person: flag it.")
    ids = lake.rows("SELECT id FROM conflicts WHERE resolved_at IS NULL AND dataset = ? AND field = ? AND file_id IN (SELECT file_id FROM files WHERE name = ?)", [x["dataset"], x["field"], x["file"]])
    for c in ids:
        lake._settle(c["id"], keep, actor)
    return dict(settled=len(ids), kept=keep)


def untouched(lake, names):
    for name in names:
        if lake.rows("SELECT 1 FROM records WHERE dataset = ? AND (excel IS NULL OR deleted OR CAST(app_at AS VARCHAR) <> '{}') LIMIT 1", [name]):
            raise LakeError(409, f"People have already changed records in {name}, and reading it again would lose that. Flag it.")


def forget(lake, name, actor):
    """Take out a wrong reading. Apps are told to drop those records. The original files stay."""
    ids = lake.rows("SELECT lake_id FROM records WHERE dataset = ?", [name])
    lake.con.execute("DELETE FROM sightings WHERE lake_id IN (SELECT lake_id FROM records WHERE dataset = ?)", [name])
    for table in ("conflicts", "places", "records"):
        lake.con.execute(f"DELETE FROM {table} WHERE dataset = ?", [name])
    lake.con.execute("UPDATE changes SET before = '{}', after = '{}', action = 'erased' WHERE dataset = ? AND action <> 'erase'", [name])
    lake._log([dict(changed_at=now(), actor=actor, source="fix", action="erase", dataset=name, lake_id=r["lake_id"], before={}, after={}) for r in ids])
    return len(ids)


def summary(lake, name):
    d = lake._dataset(name)
    rows = lake.rows("SELECT data FROM records WHERE dataset = ? AND NOT deleted ORDER BY excel_row LIMIT 3", [name])
    numbers = [f for f, t in d["fields"].items() if t in ("integer", "decimal")][:30]
    sums = lake.rows("SELECT count(*) AS n" + "".join(f", sum({q(f)}) AS {q('=' + f)}" for f in numbers) + f" FROM data.{q(name)}")[0]
    return dict(dataset=name, records=sums["n"], fields=d["fields"], totals={f: sums["=" + f] for f in numbers}, first_records=[json.loads(r["data"]) for r in rows])


def cells_of(lake, names):
    """Every cell that these datasets were read from: (file, sheet, Excel row, column)."""
    out = set()
    for name in names:
        for p in lake.rows("SELECT DISTINCT p.file_id, p.sheet, p.columns, p.first_row, p.last_row, s.row FROM places p JOIN sightings s USING (file_id, sheet) JOIN records r USING (lake_id) WHERE p.dataset = ? AND r.dataset = ? AND s.row BETWEEN p.first_row AND p.last_row", [name, name]):
            out |= {(p["file_id"], p["sheet"], p["row"], c) for c in json.loads(p["columns"])}
    return out


def keep_aside(lake, cells):
    """Store cells that a correction left out, with their values, so nothing disappears. Returns them by row."""
    rows, out = defaultdict(set), []
    for f, s, r, c in cells:
        rows[f, s, r].add(c)
    grids = {}
    for f, s, r in sorted(rows):
        if (f, s) not in grids:
            grids[f, s] = sheet_of(lake, dict(file_id=f, sheet=s))[0]
        if found := {letter(c): clean(grids[f, s][r - 1][c]) for c in sorted(rows[f, s, r]) if grids[f, s][r - 1][c] is not None}:
            out.append((f, s, r, found))
    lake._bulk("set_aside", [dict(file_id=f, sheet=s, row=r, reason="left out by a correction", cells=v) for f, s, r, v in out])
    return [dict(row=r, cells=v) for _, _, r, v in out]


def drop_dataset(lake, name):
    lake.con.execute("DELETE FROM rules WHERE kind = 'tab' AND dataset = ?", [name])
    lake.con.execute(f"DROP VIEW IF EXISTS data.{q(name)}")
    lake.con.execute("DELETE FROM datasets WHERE name = ?", [name])


def set_aside(lake, x, change, actor):
    """Notes, a chart or loose cells that the engine took for a table."""
    if set(change) - {"not_a_table", "preview"}:
        raise LakeError(422, "Send not_a_table on its own.")
    untouched(lake, [x["dataset"]])
    cells = cells_of(lake, [x["dataset"]])
    count = forget(lake, x["dataset"], actor)
    drop_dataset(lake, x["dataset"])
    lost = keep_aside(lake, cells)
    note(lake, x, "closed", actor, "not a table")
    return dict(removed=x["dataset"], records_before=count, left_out=lost[:30], left_out_rows=len(lost))


def put_aside(lake, x, change, actor):
    """A summary, choices, notes or forms: keep the cells aside, now and in later files."""
    if change.get("not_a_table") is not True:
        raise LakeError(422, "Send not_a_table: true, or close the issue if these are records.")
    done = []
    for name in x["datasets"]:
        p, d = places(lake, name)[0], lake._dataset(name)
        done.append(set_aside(lake, dict(x, dataset=name), change, actor))
        lake._bulk("rules", [dict(kind="aside", dataset=name, sheets=d["sheets"], labels=sorted(named(p["names"])), columns=[], names={})])
    return dict(removed=[r["removed"] for r in done], records_before=sum(r["records_before"] for r in done), left_out=[c for r in done for c in r["left_out"]][:30], left_out_rows=sum(r["left_out_rows"] for r in done))


def join_tabs(lake, x, change, actor):
    """Several tabs are one list. Each record gets the name of its tab, so equal rows of two tabs stay two records."""
    first, *others = x["datasets"]
    if unknown := set(change) - {"tab_field", "names", "preview"}:
        raise LakeError(422, f"Tabs are joined with tab_field and names, not {', '.join(sorted(unknown))}.")
    field, known = change.get("tab_field"), lake.tab_fields().get(first)
    if not field or slug(field) != field or (known and field != known):
        raise LakeError(422, f"Send tab_field: '{known}', as before." if known else "Send tab_field: the name of the field that will hold the tab's name, such as branch or month. Close the issue if they are different lists.")
    names = x["suggest"].get("names", {}) if change.get("names") is None else change["names"]
    if set(names) - set(others) or not all(isinstance(m, dict) for m in names.values()):
        raise LakeError(422, f"names looks like {{dataset: {{field there: field in {first}}}}}, for {', '.join(others)}.")
    lead, before = lake._dataset(first), {n: lake.rows("SELECT count(*) AS n FROM records WHERE dataset = ? AND NOT deleted", [n])[0]["n"] for n in x["datasets"]}
    untouched(lake, others)
    labels = sorted(named(lead["fields"]) - set(lead["spread"]) - {field})
    sheets, bare = set(lead["sheets"]), []
    for name in x["datasets"]:
        if name != first or not known:
            name_tab(lake, name, field, actor)
    for name in others:
        sheets |= set(lake._dataset(name)["sheets"])
        bare += [(name, p) for p in places(lake, name) if not named(p["names"])]
        join(lake, dict(x, dataset=name, other=first, tab_field=field), dict(join=True, names=names.get(name, {})), actor)
    if not known:
        lake._bulk("rules", [dict(kind="tab", dataset=first, sheets=[], labels=[], columns=[], names=dict(field=field))])
    lake._bulk("rules", [dict(kind="join", dataset=first, sheets=sorted(sheets), labels=labels, columns=[], names={})])
    lake._bulk("rules", [dict(kind="names", dataset=first, sheets=[p["sheet"]], labels=[], columns=p["columns"], names={str(c): names.get(name, {}).get(n, n) for c, n in zip(p["columns"], p["names"])}) for name, p in bare])
    note(lake, x, "closed", actor, dumps({k: v for k, v in change.items() if k != "preview"}))
    return dict(records_before=before, removed=others, **summary(lake, first))


def name_tab(lake, dataset, field, actor):
    """Write each Excel record's tab name into a field of its own."""
    fields = lake._dataset(dataset)["fields"]
    if field in fields:
        raise LakeError(422, f"{dataset} already has a field called {field}. Choose another name.")
    rows = lake.rows("SELECT lake_id, data, excel, excel_sheet, version FROM records WHERE dataset = ? AND excel IS NOT NULL", [dataset])
    at = now()
    for r in rows:
        r["tab"] = {field: r["excel_sheet"].strip()}
    lake.con.register("tab", pa.table({"lake_id": pa.array([r["lake_id"] for r in rows], pa.string()), **{k: pa.array([dumps(json.loads(r[k]) | r["tab"]) for r in rows], pa.string()) for k in ("data", "excel")}}))
    lake.con.execute("UPDATE records r SET data = tab.data, excel = tab.excel, version = r.version + 1, updated_at = ? FROM tab WHERE r.lake_id = tab.lake_id", [at])
    lake.con.unregister("tab")
    lake._log([dict(changed_at=at, actor=actor, source="fix", action="update", dataset=dataset, lake_id=r["lake_id"], before={field: None}, after=r["tab"]) for r in rows])
    fields[field] = "text"
    lake.con.execute("UPDATE datasets SET fields = ? WHERE name = ?", [json.dumps(fields, ensure_ascii=False), dataset])
    lake._view(dataset, fields)


def fix_table(lake, x, change, actor):
    """Read the dataset's sheets again with the heading row, columns and names given."""
    name, extra = x["dataset"], change.get("replaces") or []
    found = places(lake, name)
    main = found[0]
    if unknown := set(change) - {"heading_row", "columns", "first_row", "last_row", "names", "replaces", "preview"}:
        raise LakeError(422, f"A table is fixed with heading_row, columns, first_row, last_row, names and replaces, or not_a_table, not {', '.join(sorted(unknown))}.")
    for other in extra:
        if other == name or {(p["file_id"], p["sheet"]) for p in places(lake, other)} - {(p["file_id"], p["sheet"]) for p in found}:
            raise LakeError(409, f"{other} also comes from other sheets, so it cannot be replaced by this table.")
    untouched(lake, [name, *extra])
    head = change["heading_row"] if "heading_row" in change else main["header_row"]
    cols = main["columns"]
    if change.get("columns"):
        if not re.fullmatch(r"[A-Za-z]{1,3}:[A-Za-z]{1,3}", change["columns"]):
            raise LakeError(422, "columns looks like B:G.")
        a, b = map(column, change["columns"].split(":"))
        if not 0 <= b - a < 500:
            raise LakeError(422, "columns looks like B:G.")
        cols = list(range(a, b + 1))
    given = {column(k): slug(v) for k, v in (change.get("names") or {}).items()}
    if set(given) - set(cols):
        raise LakeError(422, "names has a column outside this table.")

    before = cells_of(lake, [name, *extra])
    old = {n: forget(lake, n, actor) for n in [name, *extra]}
    for n in extra:
        drop_dataset(lake, n)
    lake.con.execute("UPDATE datasets SET fields = '{}', spread = '[]', notes = '[]', needs_check = FALSE WHERE name = ?", [name])
    labels, covered = None, set()
    sources = {(p["file_id"], p["sheet"]): p for p in reversed(found)}  # one table per sheet, oldest file first
    todo = sorted(sources.values(), key=lambda p: (p["file_id"], p["sheet"]) != (main["file_id"], main["sheet"]))
    ready = []
    for p in todo:
        grid, merges = sheet_of(lake, p)
        own = p is todo[0]
        row, columns = head, cols
        if own and row is not None and not 1 <= row < len(grid):
            raise LakeError(422, f"heading_row must be between 1 and {len(grid) - 1}, or null when there is none.")
        if own and max(cols) >= len(grid[0]):
            raise LakeError(422, f"The sheet ends at column {letter(len(grid[0]) - 1)}.")
        if own and row is not None:
            labels = sorted({slug(clean(grid[row - 1][c])) for c in cols if grid[row - 1][c] is not None})
            if not labels:
                raise LakeError(422, f"Row {row} is empty in these columns.")
        elif row is not None:
            hit = lake._match_labels(grid, labels)
            if not hit:
                raise LakeError(409, f"{p['file']} has no such heading row, so one fix does not suit every file in {name}. Flag it.")
            row, columns = hit[0] + 1, hit[1]
        elif max(cols) >= len(grid[0]):
            raise LakeError(409, f"{p['file']} has fewer columns, so one fix does not suit every file in {name}. Flag it.")
        start = change["first_row"] if own and change.get("first_row") else row + 1 if row else p["first_row"]
        t, skipped = corrected(grid, merges, row - 1 if row else None, columns, given, start - 1, change.get("last_row") if own else None)
        if t is None:
            raise LakeError(422, "That leaves no rows.")
        ready.append((p, grid, t, skipped))
    for p, grid, t, skipped in sorted(ready, key=lambda r: r[0]["modified"]):
        file = lake.rows("SELECT * FROM files WHERE file_id = ?", [p["file_id"]])[0] | dict(added_by=actor)
        used = defaultdict(set)
        done = [lake._load(file, p["sheet"], grid, t, used, home=name)]
        lake._after_file(used, file, done)
        aside = {r + 1: (cells, why) for r, cells, why in skipped}
        lake._bulk("set_aside", [dict(file_id=p["file_id"], sheet=p["sheet"], row=r, reason=why, cells={letter(c): clean(grid[r - 1][c]) for c in cells if grid[r - 1][c] is not None}) for r, (cells, why) in aside.items()])
        covered |= {(p["file_id"], p["sheet"], r, c) for r in {*(r + 1 for r in t.rows), *aside, t.header_row + 1 if t.header_row is not None else 0} for c in columns}
        for r in t.rows:
            lake.con.execute("DELETE FROM set_aside WHERE file_id = ? AND sheet = ? AND row = ? AND reason <> 'only zeros'", [p["file_id"], p["sheet"], r + 1])
    lost = keep_aside(lake, before - covered)
    lake._bulk("rules", [dict(kind="heading" if head else "names", dataset=name, sheets=sorted({p["sheet"] for p in found}), labels=labels or [], columns=cols, names={str(k): v for k, v in given.items()})])
    note(lake, x, "closed", actor, dumps({k: v for k, v in change.items() if k != "preview"}))
    return dict(records_before=sum(old.values()), left_out=lost[:30], left_out_rows=len(lost), **summary(lake, name))


def join(lake, x, change, actor):
    """Move one dataset into the other, matching the rows they share. names: {field here: field there}."""
    a, b = x["dataset"], x["other"]
    if unknown := set(change) - {"join", "names", "preview"}:
        raise LakeError(422, f"Two datasets are fixed with join: true and names, not {', '.join(sorted(unknown))}.")
    if change.get("join") is not True:
        raise LakeError(422, "Send join: true, or close the issue if they are different things.")
    untouched(lake, [a])
    source, target = lake._dataset(a), lake._dataset(b)
    names = {k: slug(v) for k, v in (change.get("names") or {}).items()}
    if set(names) - set(source["fields"]) or len({names.get(f, f) for f in source["fields"]}) < len(source["fields"]):
        raise LakeError(422, f"names must map fields of {a}, each to a different field.")
    rows = lake.rows("""SELECT r.lake_id, r.excel, arg_max(s.file_id, f.modified) AS file_id, arg_max(s.sheet, f.modified) AS sheet, arg_max(s.row, f.modified) AS row
                        FROM records r JOIN sightings s USING (lake_id) JOIN files f USING (file_id) WHERE r.dataset = ? GROUP BY ALL""", [a])
    seen = lake.rows("SELECT s.* FROM sightings s JOIN records USING (lake_id) WHERE dataset = ?", [a])
    old_places = lake.rows("SELECT * FROM places WHERE dataset = ?", [a])
    there = lake.rows("SELECT count(*) AS n FROM records WHERE dataset = ? AND NOT deleted", [b])[0]["n"]
    groups = defaultdict(list)
    for r in rows:
        groups[r["file_id"], r["sheet"]].append(r)
    forget(lake, a, actor)
    lake.con.execute("UPDATE rules SET dataset = ? WHERE dataset = ? AND kind <> 'tab'", [b, a])
    drop_dataset(lake, a)
    fields = target["fields"]
    for f, t in source["fields"].items():
        fields[names.get(f, f)] = widen(fields.get(names.get(f, f), t), t)
    spread = sorted({*target["spread"], *(names.get(f, f) for f in source["spread"])})
    lake.con.execute("UPDATE datasets SET fields = ?, spread = ?, sheets = ? WHERE name = ?", [json.dumps(fields, ensure_ascii=False), json.dumps(spread, ensure_ascii=False), json.dumps(sorted({*source["sheets"], *target["sheets"]}), ensure_ascii=False), b])
    files = {f["file_id"]: f for f in lake.rows("SELECT * FROM files")}
    shared = 0
    for (file_id, sheet), group in sorted(groups.items(), key=lambda g: files[g[0][0]]["modified"]):
        group.sort(key=lambda r: r["row"])
        incoming = [(n, {names.get(f, f): v for f, v in json.loads(r["excel"]).items()}) for n, r in enumerate(group)]  # n, because two tables can share an Excel row
        mine = named({f for _, v in incoming for f in v}) or {f for _, v in incoming for f in v}
        keys = sorted((mine & set(target["fields"])) - set(spread) - {"_rescued"}) or sorted(mine)
        overlap, keys = lake._agree([v for _, v in incoming], [json.loads(r["e"]) for r in lake.rows("SELECT coalesce(excel, data) AS e FROM records WHERE dataset = ?", [b])], keys) if not x.get("tab_field") else (0.0, keys)  # rows of two tabs are never the same record
        file, used = files[file_id] | dict(added_by=actor), defaultdict(set)
        done = lake._merge(b, file, sheet, incoming, keys, overlap, set(), used[b])
        shared += done["changed"] + done["already_known"]
        fresh = {s["row"]: s["lake_id"] for s in lake.rows("SELECT row, lake_id FROM sightings WHERE file_id = ? AND sheet = ? AND lake_id IN (SELECT lake_id FROM records WHERE dataset = ?)", [file_id, sheet, b])}
        lake.con.execute("DELETE FROM sightings WHERE file_id = ? AND sheet = ? AND lake_id IN (SELECT lake_id FROM records WHERE dataset = ?)", [file_id, sheet, b])
        moved = {r["lake_id"]: fresh[n] for n, r in enumerate(group) if n in fresh}
        lake._bulk("sightings", [s | dict(lake_id=moved[s["lake_id"]]) for s in seen if s["lake_id"] in moved])
        for n, r in enumerate(group):
            if n in fresh:
                lake.con.execute("UPDATE records SET excel_row = ? WHERE lake_id = ? AND excel_sheet = ? AND excel_at = ?", [r["row"], fresh[n], sheet, file["modified"]])
        lake._bulk("conflicts", lake._missing(b, file, used[b]))
    lake._bulk("places", [p | dict(dataset=b) for p in old_places])
    lake._view(b, fields)
    lake._bulk("rules", [dict(kind="join", dataset=b, sheets=source["sheets"], labels=sorted(named(source["fields"]) - set(source["spread"]) - {x.get("tab_field")}), columns=[], names=names)])
    note(lake, x, "closed", actor, dumps({k: v for k, v in change.items() if k != "preview"}))
    return dict(records_before={a: len(rows), b: there}, rows_in_both=shared, removed=a, **summary(lake, b))

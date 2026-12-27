"""The permanent lake: one folder with the original files, the clean records and every change ever made to them."""
import hashlib
import io
import itertools
import json
import re
import threading
import uuid
import zipfile
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
from pathlib import Path

import duckdb
import pyarrow as pa
from rapidfuzz import fuzz

from .columns import clean, is_serial, spread_columns
from .engine import letter, q, slug, typed
from .rows import train
from .tables import CHECK, SCAN, corrected, find_tables, read_workbook

MAX_FILE = 100 << 20
MAX_UNPACKED = 2 << 30  # an .xlsx is a zip: refuse one that unpacks to something huge
TYPES = (".xlsx", ".xlsm", ".xls", ".xlsb")
UNNAMED_TAB = re.compile(r"(sheet|table)[\s_]*\d*", re.I)
SQL = {"integer": "BIGINT", "decimal": "DOUBLE", "date": "DATE", "datetime": "TIMESTAMP", "boolean": "BOOLEAN"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS files (file_id VARCHAR, name VARCHAR, bytes BIGINT, modified TIMESTAMP, added_at TIMESTAMP, added_by VARCHAR, status VARCHAR, summary JSON);
CREATE TABLE IF NOT EXISTS datasets (name VARCHAR, fields JSON, spread JSON, sheets JSON, needs_check BOOLEAN, notes JSON, created_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS records (lake_id VARCHAR, dataset VARCHAR, data JSON, excel JSON, excel_at TIMESTAMP, excel_sheet VARCHAR, excel_row INTEGER, app_at JSON,
    version INTEGER, deleted BOOLEAN, created_at TIMESTAMP, updated_at TIMESTAMP);
CREATE TABLE IF NOT EXISTS changes (seq BIGINT, changed_at TIMESTAMP, actor VARCHAR, source VARCHAR, action VARCHAR, dataset VARCHAR, lake_id VARCHAR,
    before JSON, after JSON, file_id VARCHAR, sheet VARCHAR, row INTEGER);
CREATE TABLE IF NOT EXISTS sightings (lake_id VARCHAR, file_id VARCHAR, sheet VARCHAR, row INTEGER);
CREATE TABLE IF NOT EXISTS set_aside (file_id VARCHAR, sheet VARCHAR, row INTEGER, reason VARCHAR, cells JSON);
CREATE TABLE IF NOT EXISTS conflicts (id VARCHAR, lake_id VARCHAR, dataset VARCHAR, field VARCHAR, app_value JSON, excel_value JSON, file_id VARCHAR,
    opened_at TIMESTAMP, resolved_at TIMESTAMP, resolved_by VARCHAR, kept VARCHAR);
CREATE TABLE IF NOT EXISTS erased (prints JSON);
CREATE TABLE IF NOT EXISTS places (dataset VARCHAR, file_id VARCHAR, sheet VARCHAR, header_row INTEGER, first_row INTEGER, last_row INTEGER, columns JSON, names JSON);
CREATE TABLE IF NOT EXISTS rules (kind VARCHAR, dataset VARCHAR, sheets JSON, labels JSON, columns JSON, names JSON);
CREATE TABLE IF NOT EXISTS issue_notes (id VARCHAR, status VARCHAR, actor VARCHAR, at_time TIMESTAMP, note VARCHAR);
CREATE SCHEMA IF NOT EXISTS data;
"""


class Rehearsed(Exception):
    """Ends a preview: everything is undone and the result handed back."""


class LakeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def dumps(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, default=lambda v: v.isoformat() if isinstance(v, (date, datetime)) else str(v))


def text(v):
    """A value as text, however its column was typed in each file. Blank and zero are both nothing: sheets switch between them freely."""
    if v in (None, "", 0, "0"):
        return None
    return str(int(v) if isinstance(v, float) and v.is_integer() else v).strip().removesuffix("T00:00:00")


def same(a, b):
    return a == b or text(a) == text(b)


def plain(v):
    return None if (t := text(v)) is None else t.lower()


def saved_date(data, name):
    """When the workbook was last saved, as written inside the file."""
    if name.lower().endswith(".xls") or not zipfile.is_zipfile(io.BytesIO(data)):  # an old .xls is no zip, but can hold one
        return None
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except Exception as e:  # damage gives many kinds of error. Its size is unknown too, so it must not reach the reader
        raise LakeError(422, "the file is damaged. Open it in Excel, save it again and send that copy.") from e
    with z:
        if sum(i.file_size for i in z.infolist()) > MAX_UNPACKED:
            raise LakeError(413, f"{name} unpacks to more than {MAX_UNPACKED >> 30} GB.")
        try:
            core = z.read("docProps/core.xml").decode("utf-8", "replace")
            return datetime.fromisoformat(re.search(r"<dcterms:modified[^>]*>(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)", core)[1])
        except Exception:  # no date inside, or only that part is damaged: the sheets can still be read
            return None


def named(fields):
    """Fields that have a real name. Unnamed columns (column_ab) sit in different places in each file."""
    return {f for f in fields if not re.fullmatch(r"column_[a-z]{1,3}(_\d+)?", f)}


def undated(sheet):
    """A tab name without its dates: "Expenses up to 30NOV" is next month's "Expenses up to 31st dec"."""
    return re.sub(r"\d+(st|nd|rd|th)?|(?<![a-z])(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\b", " ", sheet.lower().replace("_", " ")).strip()


def widen(a, b):
    if a == b or b == "empty":
        return a
    return b if a == "empty" else "decimal" if {a, b} == {"integer", "decimal"} else "datetime" if {a, b} == {"date", "datetime"} else "text"


class Lake:
    """All access goes through one connection and one lock, because one process owns the DuckDB file."""

    def __init__(self, folder, model=None):
        self.folder = Path(folder)
        (self.folder / "files").mkdir(parents=True, exist_ok=True)
        self.con = duckdb.connect(str(self.folder / "lake.duckdb"))
        self.con.execute(SCHEMA)
        self.lock = threading.RLock()
        self.model = model or train()

    def close(self):
        with self.lock:
            self.con.close()

    # ---------- small helpers ----------

    def rows(self, sql, args=()):
        with self.lock:
            cur = self.con.execute(sql, list(args))
            names = [d[0] for d in cur.description]
            return [dict(zip(names, r)) for r in cur.fetchall()]

    def _bulk(self, table, rows):
        if not rows:
            return
        cols = {k: pa.array([dumps(r[k]) if isinstance(r[k], (dict, list)) else r[k] for r in rows]) for k in rows[0]}
        self.con.register("bulk", pa.table(cols))
        self.con.execute(f"INSERT INTO {table} BY NAME SELECT * FROM bulk")
        self.con.unregister("bulk")

    def _log(self, entries):
        seq = self.con.execute("SELECT coalesce(max(seq), 0) FROM changes").fetchall()[0][0]
        self._bulk("changes", [dict(seq=seq + i, **e) for i, e in enumerate(entries, 1)])

    def _transaction(self):
        lake = self

        class Tx:
            def __enter__(self):
                lake.lock.acquire()
                try:
                    lake.con.execute("BEGIN")
                except BaseException:
                    lake.lock.release()
                    raise

            def __exit__(self, kind, *_):
                try:
                    lake.con.execute("ROLLBACK" if kind else "COMMIT")
                finally:
                    lake.lock.release()

        return Tx()

    def _dataset(self, name):
        found = self.rows("SELECT * FROM datasets WHERE name = ?", [name])
        if not found:
            raise LakeError(404, f"No dataset called {name}.")
        d = found[0]
        return d | {k: json.loads(d[k]) for k in ("fields", "spread", "sheets", "notes")}

    def _record(self, lake_id):
        found = self.rows("SELECT * FROM records WHERE lake_id = ?", [lake_id])
        if not found:
            raise LakeError(404, "No record with that lake ID.")
        r = found[0]
        return r | {k: json.loads(r[k]) if r[k] else None for k in ("data", "excel", "app_at")}

    def _view(self, name, fields):
        """A typed SQL view per dataset, so the clean data can be queried as an ordinary table."""
        path = lambda f: "'$.\"" + f.replace("'", "''") + "\"'"
        cols = "".join(f", TRY_CAST(data->>{path(f)} AS {SQL.get(t, 'VARCHAR')}) AS {q(f)}" for f, t in fields.items())
        self.con.execute(f"CREATE OR REPLACE VIEW data.{q(name)} AS SELECT lake_id{cols} FROM records WHERE dataset = '{name.replace(chr(39), chr(39) * 2)}' AND NOT deleted")

    # ---------- Excel in ----------

    def add_file(self, name, data, actor="unknown", modified=None, preview=False, newest_wins=False):
        """preview: say what would happen and keep nothing. newest_wins: settle this file's questions in its favour (see _settle_file)."""
        name = re.sub(r"[\x00-\x1f]", "", name.replace("\\", "/").split("/")[-1])[:200]
        ending = Path(name).suffix.lower()
        if ending not in TYPES:
            raise LakeError(415, f"Send an Excel file ({', '.join(TYPES)}).")
        if len(data) > MAX_FILE:
            raise LakeError(413, f"Files can be up to {MAX_FILE >> 20} MB.")
        file_id = hashlib.sha256(data).hexdigest()
        if old := self.rows("SELECT name, summary FROM files WHERE file_id = ? AND status = 'loaded'", [file_id]):
            return dict(file_id=file_id, name=old[0]["name"], already_loaded=True, tables=[])
        saved = damaged = None
        try:
            saved = saved_date(data, name)  # also refuses a file that unpacks too big
        except LakeError as e:
            if e.status != 422:
                raise
            damaged = e
        modified = now() if newest_wins else modified or saved or now()
        original = self.folder / "files" / f"{file_id}{ending}"
        part = original.with_name(original.name + f".{uuid.uuid4().hex}.part")
        part.write_bytes(data)
        part.replace(original)  # the original is safe on disk before anything is read from it
        entry = dict(file_id=file_id, name=name, bytes=len(data), modified=modified, added_at=now(), added_by=actor)
        try:
            if damaged:
                raise damaged
            found = [(sheet, grid, *self._find(sheet, grid, merges)) for sheet, grid, merges in read_workbook(original)]
            with self._transaction():
                if self.rows("SELECT 1 FROM files WHERE file_id = ? AND status = 'loaded'", [file_id]):
                    return dict(file_id=file_id, name=name, already_loaded=True, tables=[])
                self.con.execute("DELETE FROM files WHERE file_id = ?", [file_id])
                summary, used = [], defaultdict(set)
                for sheet, grid, tables, skipped in found:
                    self._bulk("set_aside", [dict(file_id=file_id, sheet=sheet, row=r + 1, reason=why, cells={letter(c): clean(grid[r][c]) for c in cols if grid[r][c] is not None})
                                             for r, cols, why in skipped])
                    summary += [self._load(entry, sheet, grid, t, used, totals=[r for r, _, why in skipped if why.startswith("total row")]) for t in tables]
                self._after_file(used, entry, summary, newest_wins)
                if newest_wins:
                    self._settle_file(entry, summary)
                self._bulk("files", [entry | dict(status="loaded", summary=summary)])
                if preview:
                    raise Rehearsed({d: self._all(d) for d in used})
        except Rehearsed as done:
            if not self.rows("SELECT 1 FROM files WHERE file_id = ?", [file_id]):
                original.unlink(missing_ok=True)
            return dict(file_id=file_id, name=name, already_loaded=False, tables=summary, records=done.args[0])
        except Exception as e:
            if preview:
                if not self.rows("SELECT 1 FROM files WHERE file_id = ?", [file_id]):
                    original.unlink(missing_ok=True)
                raise LakeError(422, f"{name} could not be loaded: {e}") from e
            with self._transaction():
                self.con.execute("DELETE FROM files WHERE file_id = ?", [file_id])
                self._bulk("files", [entry | dict(status="failed", summary={"error": str(e)[:500]})])
            raise LakeError(422, f"{name} could not be loaded: {e}") from e
        return dict(file_id=file_id, name=name, already_loaded=False, tables=summary)

    def _all(self, dataset):
        return [self._shown(r | dict(data=json.loads(r["data"]))) for r in self.rows("SELECT * FROM records WHERE dataset = ? AND NOT deleted ORDER BY created_at, excel_row, lake_id", [dataset])]

    def _settle_file(self, file, summary):
        """The people who keep the workbook sent it, so it is right: its values win, rows it no longer has are deleted, and so are rows
        below its total line. A row deleted this way comes back when a later file has it again. Two equal rows are both kept."""
        actor, below = file["added_by"], {(t["dataset"], t["sheet"], r) for t in summary for r in t["below_total"]}
        for c in self.rows("SELECT id, field, excel_value FROM conflicts WHERE file_id = ? AND resolved_at IS NULL ORDER BY field = '_row'", [file["file_id"]]):
            twin = c["field"] == "_row" and json.loads(c["excel_value"]) == "same as another record"
            self._settle(c["id"], "app" if twin else "excel", actor)
        put_aside = {r["lake_id"] for r in self.rows("SELECT lake_id FROM conflicts WHERE field = '_row' AND kept = 'excel'")}
        for s in self.rows("SELECT r.*, s.sheet, s.row FROM sightings s JOIN records r USING (lake_id) WHERE s.file_id = ?", [file["file_id"]]):
            if (s["dataset"], s["sheet"], s["row"]) in below:
                if not s["deleted"]:
                    ask = self._ask(s["lake_id"], s["dataset"], "below the total line", file, now())
                    self._bulk("conflicts", [ask])
                    self._settle(ask["id"], "excel", actor)
            elif s["deleted"] and s["lake_id"] in put_aside:
                self._flag(s, False, actor, "restore")
        self.con.execute("""UPDATE conflicts c SET resolved_at = ?, resolved_by = ?, kept = 'excel' FROM records r WHERE r.lake_id = c.lake_id AND c.field = '_row' AND c.resolved_at IS NULL
            AND (r.deleted OR r.lake_id IN (SELECT lake_id FROM sightings WHERE file_id = ?))""", [now(), actor, file["file_id"]])  # older questions this file has answered

    def _after_file(self, used, file, summary, ask_again=False):
        """Look for missing rows after every tab, because a sheet may have been split over several."""
        for dataset, ids in used.items():
            asked = self._missing(dataset, file, ids, ask_again)
            self._bulk("conflicts", asked)
            next(s for s in summary if s["dataset"] == dataset)["conflicts"] += len(asked)

    def _find(self, sheet, grid, merges):
        """Find the tables, using earlier corrections first."""
        rules = [r | {k: json.loads(r[k]) for k in ("sheets", "labels", "columns", "names")} for r in self.rows("SELECT * FROM rules WHERE kind <> 'join'")]
        fixed, aside = [], []
        for rule in rules:
            if rule["kind"] == "heading" and grid and (sheet in rule["sheets"] or len(rule["labels"]) >= 4) and (hit := self._match_labels(grid, rule["labels"])):
                given = {hit[1][rule["columns"].index(int(c))]: n for c, n in rule["names"].items() if len(hit[1]) == len(rule["columns"])}
                t, skipped = corrected(grid, merges, hit[0], hit[1], given, hit[0] + 1)
                if t:
                    fixed.append(t)
                    aside += skipped
                    grid = [[None if c in set(hit[1]) else v for c, v in enumerate(r)] for r in grid]
        tables, skipped = find_tables(grid, merges, self.model)
        for rule in rules:
            for t in [t for t in tables if rule["kind"] == "aside" and sheet in rule["sheets"] and self._has(t.names, rule["labels"])]:
                tables.remove(t)
                skipped += [(r, t.columns, "set aside before: not records") for r in ([] if t.header_row is None else [t.header_row]) + t.rows]
        for t in tables:
            for rule in rules:
                if rule["kind"] == "names" and t.header_row is None and sheet in rule["sheets"] and set(t.columns) <= set(rule["columns"]):
                    t.names = [rule["names"].get(str(c), n) for c, n in zip(t.columns, t.names)]
                    t.confidence = 1.0
        return fixed + tables, aside + skipped

    @staticmethod
    def _has(names, labels):
        return bool(labels) and len({slug(n) for n in names if n} & set(labels)) >= 0.9 * len(labels)

    def tab_fields(self):
        """Datasets made of several tabs, with the field that holds the tab's name."""
        return {r["dataset"]: json.loads(r["names"])["field"] for r in self.rows("SELECT dataset, names FROM rules WHERE kind = 'tab'")}

    def _other_tabs(self, dataset, field, sheet):
        """Records of the other tabs. Equal rows of two branches are two records. A tab that is not known yet may be a renamed one, so then nothing is ruled out."""
        tabs = {r["lake_id"]: json.loads(r["base"]).get(field) for r in self.rows("SELECT lake_id, coalesce(excel, data) AS base FROM records WHERE dataset = ?", [dataset])} if field else {}
        return {i for i, t in tabs.items() if t not in (None, sheet.strip())} if sheet.strip() in tabs.values() else set()

    @staticmethod
    def _match_labels(grid, labels):
        """The row that holds nearly all of these headings: (row, columns from the first to the last of them)."""
        for n, r in enumerate(grid[:SCAN]):
            at = [c for c, v in enumerate(r) if v is not None and slug(clean(v)) in labels]
            if at and len({slug(clean(r[c])) for c in at}) >= max(min(2, len(labels)), 0.9 * len(labels)):
                return n, list(range(at[0], at[-1] + 1))
        return None

    def _load(self, file, sheet, grid, t, used, home=None, totals=()):
        """used: per dataset, the records that this file has already filled from another table or tab. home: the dataset it must go to."""
        for rule in self.rows("SELECT * FROM rules WHERE kind = 'join'") if home is None else []:
            if sheet in json.loads(rule["sheets"]) and self._has(t.names, json.loads(rule["labels"])):
                home, renamed = rule["dataset"], json.loads(rule["names"])
                t.names = [renamed.get(slug(n), n) if n else n for n in t.names]
        names, cols, rescued = typed(grid, t)
        types = {n: c["type"] for n, c in zip(names, cols)}
        incoming = []
        for i, r in enumerate(t.rows):
            row = {n: c["values"][i] for n, c in zip(names, cols) if c["values"][i] is not None}
            row = json.loads(dumps(row))  # same form as stored records
            if rescued[i]:
                row["_rescued"] = rescued[i]
            if all(plain(v) is None for v in row.values()):
                self._bulk("set_aside", [dict(file_id=file["file_id"], sheet=sheet, row=r + 1, reason="only zeros", cells=row)])
                continue
            incoming.append((r + 1, row))
        spread = spread_columns(t.names, cols)
        loose = {n for n, c in zip(names, cols) if is_serial(c)} | ({names[i] for i in spread[0]} if spread else set())
        real = {n for n, original in zip(names, t.names) if original}
        name, overlap, keys, copy = self._home(sheet, real, set(names), loose, incoming, used, home)
        check = t.confidence < CHECK
        field = self.tab_fields().get(name)
        field = None if field in names else field
        apart = self._other_tabs(name, field, sheet)
        if field:
            types[field] = "text"
            for _, row in incoming:
                row[field] = sheet.strip()
        if name is None:
            base = slug(sheet) if not UNNAMED_TAB.fullmatch(sheet.strip()) else slug(f"{slug(Path(file['name']).stem)[:30]}_{slug(sheet)}")
            taken = {d["name"] for d in self.rows("SELECT name FROM datasets")}
            name = next(n for n in itertools.chain([base], (f"{base}_{k}" for k in itertools.count(2))) if n not in taken)
            self._bulk("datasets", [dict(name=name, fields=types, spread=[names[i] for i in spread[0]] if spread else [], sheets=[sheet], needs_check=check, notes=t.notes, created_at=now())])
            fields = types
        else:
            known = self._dataset(name)
            fields = known["fields"]
            for n, kind in types.items():
                fields[n] = widen(fields.get(n, kind), kind)
            self.con.execute("UPDATE datasets SET fields = ?, spread = ?, sheets = ? WHERE name = ?", [json.dumps(fields, ensure_ascii=False), json.dumps(sorted({*known["spread"], *(names[i] for i in (spread[0] if spread else []))}), ensure_ascii=False), json.dumps(sorted({*known["sheets"], sheet}), ensure_ascii=False), name])
        result = self._merge(name, file, sheet, incoming, keys or sorted((real or set(names)) - loose or set(names)), overlap, set() if copy else used[name] | apart, used[name], names)
        last = max((r for r in totals if t.rows[0] < r <= t.rows[-1] + 3), default=None)  # its total line may stand just under it
        self._view(name, fields)
        self._bulk("places", [dict(dataset=name, file_id=file["file_id"], sheet=sheet, header_row=None if t.header_row is None else t.header_row + 1, first_row=t.rows[0] + 1, last_row=t.rows[-1] + 1, columns=t.columns, names=names)])
        return dict(dataset=name, sheet=sheet, rows=len(incoming), needs_check=check, repeats_a_tab=copy, notes=t.notes, **result,
                    total=None if last is None else dict(row=last + 1, values=json.loads(dumps({n: grid[last][c] for n, c in zip(names, t.columns) if grid[last][c] is not None}))),
                    below_total=[] if last is None else [r + 1 for r in t.rows if r > last])

    def _home(self, sheet, real, names, loose, incoming, used, home=None):
        """The dataset this table belongs to: same columns, and either mostly the same rows or a matching sheet name.
        Returns its name, the share of rows in common, the columns to match rows on, and whether it only repeats a tab of the same file."""
        best, best_score, tab_fields = (None, 0.0, None, False), 0.0, self.tab_fields()
        for d in self.rows("SELECT name, fields, spread, sheets FROM datasets WHERE ? IS NULL OR name = ?", [home, home]):
            fields = set(json.loads(d["fields"]))
            if home:
                best = (home, 0.0, None, False)
            if bool(real) != bool(named(fields)):
                continue
            mine, theirs = (real, named(fields) - set(json.loads(d["spread"]))) if real else (names, fields)
            shared = mine & theirs
            if not shared or not home and (len(shared) < 3 or len(shared) / min(len(mine), len(theirs)) < 0.7):
                continue
            keys = sorted(shared - loose) or sorted(shared)
            new = [row for _, row in incoming]
            known = [(r["lake_id"], json.loads(r["base"])) for r in self.rows("SELECT lake_id, coalesce(excel, data) AS base FROM records WHERE dataset = ?", [d["name"]])]
            apart = self._other_tabs(d["name"], tab_fields.get(d["name"]), sheet)
            known = [(i, r) for i, r in known if i not in apart]
            old, copy = [r for _, r in known], False
            if d["name"] in used:  # another tab of this file is already here: either this one repeats it, or it must match what is left
                copy = d["name"] not in tab_fields and abs(len(new) - len(old)) <= 0.05 * len(old) and self._overlap(new, old, keys) >= 0.95
                old = old if copy else [r for i, r in known if i not in used[d["name"]]]
            overlap, keys = self._agree(new, old, keys)
            alike = real and fuzz.ratio(undated(sheet), undated(d["name"])) >= 85
            if UNNAMED_TAB.fullmatch(sheet.strip()):  # "Sheet1" says nothing, so all the columns must agree
                alike = mine == theirs and len(mine) >= 4 and sheet in json.loads(d["sheets"])
            score = overlap + 0.3 * (sheet in json.loads(d["sheets"]))  # the tab's own dataset wins over a similar one
            if home or (overlap >= 0.5 or alike) and (best[0] is None or score > best_score):
                best, best_score = (d["name"], overlap, keys, copy), score
        return best

    @staticmethod
    def _agree(new, old, keys):
        """The share of rows in common and the columns that show it."""
        overlap = Lake._overlap(new, old, keys)
        if overlap < 0.5:  # one column may have been rewritten everywhere, such as phone numbers in a new format
            steady = [k for k in keys if Lake._overlap(new, old, [k]) >= 0.5]
            if len(steady) >= 3 and len({Lake._key(r, steady) for r in new}) >= 0.7 * len(new) and (again := Lake._overlap(new, old, steady)) >= 0.5:
                return again, steady
        return overlap, keys

    @staticmethod
    def _overlap(new, old, keys):
        a, b = Counter(Lake._key(r, keys) for r in new), Counter(Lake._key(r, keys) for r in old)
        return (a & b).total() / max(1, min(a.total(), b.total()))

    @staticmethod
    def _key(row, keys):
        return tuple(plain(row.get(k)) for k in keys)

    def _merge(self, dataset, file, sheet, incoming, keys, overlap, taken, filled, columns=()):
        """Match rows to known records by what Excel said last time, then apply only real differences."""
        known = [r | {k: json.loads(r[k]) if r[k] else None for k in ("data", "excel", "app_at")}
                 for r in self.rows("SELECT * FROM records WHERE dataset = ? ORDER BY excel_row", [dataset])]
        waiting = defaultdict(list)
        for r in sorted((r for r in known if r["lake_id"] not in taken), key=lambda r: (r["excel_sheet"] == sheet, -(r["excel_row"] or 0))):  # popped from the end
            waiting[self._key(r["excel"] or r["data"], keys)].append(r)
        pairs, rest, twins = [], [], set()
        for row, values in incoming:
            match = waiting[self._key(values, keys)]
            if match and overlap < 0.5 and not any(re.fullmatch(r"\d{4}-\d\d-\d\d(T.*)?", str(v)) for v in values.values()):
                twins.add(row)  # another month's "Rent 5000", or the same customer again? Keep both and ask
                rest.append((row, values))
            elif match:
                pairs.append((row, values, match.pop()))
            else:
                rest.append((row, values))
        if rest and overlap >= 0.5:  # a newer version of the same sheet: look for rows that were edited
            left = [r for group in waiting.values() for r in group]
            edited = self._edited(rest, left, keys)
            pairs += [(rest[i][0], rest[i][1], left[j]) for i, j in edited.items()]
            rest = [x for i, x in enumerate(rest) if i not in edited]

        gone = [set(json.loads(r["prints"])) for r in self.rows("SELECT prints FROM erased")]
        at, log, new, seen, updated, conflicts = now(), [], [], [], [], []
        where = dict(actor=file["added_by"], source="excel", dataset=dataset, file_id=file["file_id"], sheet=sheet)
        blocked = 0
        for row, values in rest:
            if gone and self._is_erased(values, gone):
                blocked += 1
                continue
            lake_id = str(uuid.uuid4())
            new.append(dict(lake_id=lake_id, dataset=dataset, data=values, excel=values, excel_at=file["modified"], excel_sheet=sheet, excel_row=row, app_at={}, version=1, deleted=False, created_at=at, updated_at=at))
            log.append(dict(changed_at=at, action="insert", lake_id=lake_id, before={}, after=values, row=row, **where))
            seen.append(dict(lake_id=lake_id, file_id=file["file_id"], sheet=sheet, row=row))
            if row in twins:
                conflicts.append(self._ask(lake_id, dataset, "same as another record", file, at))
        for row, values, r in pairs:
            seen.append(dict(lake_id=r["lake_id"], file_id=file["file_id"], sheet=sheet, row=row))
            if r["excel_at"] and file["modified"] < r["excel_at"]:
                continue  # an older copy never changes anything
            base = r["excel"] or {}
            if r["excel_sheet"] and undated(r["excel_sheet"]) == undated(sheet):  # the same tab again: a cell that had a value and is empty now was emptied (or holds something else now, see _rescued)
                values = {f: None for f in {*columns, "_rescued"} & base.keys() if text(base[f]) is not None} | values
            before, after = {}, {}
            for f, v in values.items():
                if same(v, base.get(f)) or same(v, r["data"].get(f)):
                    continue  # Excel did not change it, or already agrees
                edited_at = r["app_at"].get(f) or (r["created_at"].isoformat() if r["excel"] is None else None)
                if edited_at is None:
                    before[f], after[f] = r["data"].get(f), v
                elif file["modified"] > datetime.fromisoformat(edited_at) and not r["deleted"]:
                    conflicts.append(dict(id=str(uuid.uuid4()), lake_id=r["lake_id"], dataset=dataset, field=f, app_value=dumps(r["data"].get(f)), excel_value=dumps(v), file_id=file["file_id"], opened_at=at))
            changed = dict(lake_id=r["lake_id"], data=r["data"] | after, excel=base | values, excel_at=file["modified"], excel_sheet=sheet, excel_row=row, version=r["version"] + bool(after), updated_at=at if after else r["updated_at"])
            updated.append(changed)
            if after:
                log.append(dict(changed_at=at, action="update", lake_id=r["lake_id"], before=before, after=after, row=row, **where))
        if overlap >= 0.5 and pairs and 2 * sum(bool(r["excel_at"]) and r["excel_at"] > file["modified"] for _, _, r in pairs) > len(pairs):
            conflicts += [self._ask(r["lake_id"], dataset, "not in the newest sheet", file, at) for r in new]  # this file is the older version
        self._bulk("records", new)
        self._bulk("sightings", seen)
        filled |= {s["lake_id"] for s in seen}
        self._bulk("conflicts", conflicts)
        if updated:
            self.con.register("up", pa.table({k: pa.array([dumps(u[k]) if isinstance(u[k], dict) else u[k] for u in updated]) for k in updated[0]}))
            self.con.execute("UPDATE records r SET data = up.data, excel = up.excel, excel_at = up.excel_at, excel_sheet = up.excel_sheet, excel_row = up.excel_row, version = up.version, updated_at = up.updated_at FROM up WHERE r.lake_id = up.lake_id")
            self.con.unregister("up")
        self._log(log)
        changed = sum(e["action"] == "update" for e in log)
        return dict(new=len(new), changed=changed, already_known=len(pairs) - changed, conflicts=len(conflicts), blocked=blocked)

    def _missing(self, dataset, file, here, ask_again=False):
        """Rows that an older version of the same sheet has and this file does not. A person decides: Excel cannot say why."""
        known = {r["lake_id"]: r for r in self.rows("SELECT lake_id, excel_at, deleted FROM records WHERE dataset = ?", [dataset])}
        sheets = defaultdict(set)
        for s in self.rows("SELECT lake_id, s.file_id, s.sheet FROM sightings s JOIN records USING (lake_id) WHERE dataset = ? AND s.file_id <> ?", [dataset, file["file_id"]]):
            sheets[s["file_id"], s["sheet"]].add(s["lake_id"])
        older = set().union(*(ids for ids in sheets.values() if 2 * len(ids & here) >= len(ids)))
        asked = {r["lake_id"] for r in self.rows("SELECT lake_id FROM conflicts WHERE dataset = ? AND field = '_row' AND (kept = 'app' OR resolved_at IS NULL AND NOT ?)", [dataset, ask_again])}
        return [self._ask(i, dataset, "not in the newest sheet", file, now()) for i in sorted(older - here - asked) if not known[i]["deleted"] and known[i]["excel_at"] <= file["modified"]]

    @staticmethod
    def _ask(lake_id, dataset, why, file, at):
        """A question about a whole row: keep it ("app") or delete it ("excel")."""
        return dict(id=str(uuid.uuid4()), lake_id=lake_id, dataset=dataset, field="_row", app_value=dumps("in the lake"), excel_value=dumps(why), file_id=file["file_id"], opened_at=at)

    @staticmethod
    def _edited(rest, left, keys):
        """Pair rows that share at least 70% of their filled fields (half, if also on the same Excel row), best pairs first. Returns {new position: old position}."""
        index = defaultdict(list)
        old = [Lake._key(r["excel"] or r["data"], keys) for r in left]
        for j, key in enumerate(old):
            for f, v in enumerate(key):
                if v is not None:
                    index[f, v].append(j)
        scored = []
        for i, (row, values) in enumerate(rest):
            key = Lake._key(values, keys)
            hits = Counter(j for f, v in enumerate(key) if v is not None for j in index.get((f, v), ())[:500])
            for j, n in hits.items():
                filled = sum(a is not None or b is not None for a, b in zip(key, old[j]))
                if n >= 2 and n / filled >= (0.5 if row == left[j]["excel_row"] else 0.7):
                    scored.append((-n / filled, abs(row - (left[j]["excel_row"] or 0)), i, j))
        out, used = {}, set()
        for _, _, i, j in sorted(scored):
            if i not in out and j not in used:
                out[i] = j
                used.add(j)
        return out

    @staticmethod
    def _prints(values):
        """Short fingerprints of a row's values. Together they recognise the row; one alone is too short to give a value away."""
        return {hashlib.sha256(f"{k}={plain(v)}".encode()).hexdigest()[:4] for k, v in values.items() if k != "_rescued" and plain(v) is not None}

    @staticmethod
    def _is_erased(values, gone):
        mine = Lake._prints(values)
        return any(len(mine & g) >= max(min(2, len(mine)), 0.7 * min(len(mine), len(g))) for g in gone if g and mine)

    # ---------- app changes ----------

    def _checked(self, dataset, values):
        """Validate values from an app. Unknown fields are added to the dataset, wrong types are refused."""
        if not isinstance(values, dict) or not values:
            raise LakeError(422, "Send at least one field.")
        fields, added = dataset["fields"], False
        for f, v in values.items():
            if slug(f) != f:
                raise LakeError(422, f"Field names use lower case letters, digits and _: try '{slug(f)}' instead of '{f}'.")
            if isinstance(v, (dict, list)):
                raise LakeError(422, f"{f}: send a single value.")
            kind = "boolean" if isinstance(v, bool) else "integer" if isinstance(v, int) else "decimal" if isinstance(v, float) else "text"
            if f not in fields or (fields[f] == "empty" and v is not None):
                fields[f], added = kind if v is not None else "empty", True
                continue
            want = fields[f]
            good = v is None or want == "empty" or {"integer": kind == "integer", "decimal": kind in ("integer", "decimal"), "boolean": kind == "boolean"}.get(want, kind == "text")
            if good and want in ("date", "datetime") and v is not None:
                try:
                    good = date.fromisoformat(v).isoformat() == v if want == "date" else datetime.fromisoformat(v).tzinfo is None
                except ValueError:
                    good = False
            if not good:
                raise LakeError(422, f"{f} must be {dict(date='a date like 2026-12-31', datetime='a time like 2026-12-31T14:30:00').get(want, want)}.")
        if added:
            self.con.execute("UPDATE datasets SET fields = ? WHERE name = ?", [json.dumps(fields, ensure_ascii=False), dataset["name"]])
            self._view(dataset["name"], fields)
        return values

    def add_dataset(self, name):
        """An empty dataset for records an app sends itself. Asking again changes nothing."""
        if not name or slug(name) != name:
            raise LakeError(422, "Dataset names use lower case letters, digits and _.")
        with self._transaction():
            if not self.rows("SELECT 1 FROM datasets WHERE name = ?", [name]):
                self._bulk("datasets", [dict(name=name, fields={}, spread=[], sheets=[], needs_check=False, notes=[], created_at=now())])
                self._view(name, {})
        return dict(name=name)

    def create(self, dataset, values, actor, lake_id=None):
        """An app may choose the lake_id, so sending the same request again after a network failure adds nothing."""
        try:
            lake_id = str(uuid.UUID(lake_id)) if lake_id else str(uuid.uuid4())
        except ValueError:
            raise LakeError(422, "lake_id must be a UUID.") from None
        with self._transaction():
            if self.rows("SELECT 1 FROM changes WHERE lake_id = ? LIMIT 1", [lake_id]):
                r = self._record(lake_id)
                if r["dataset"] != dataset:
                    raise LakeError(409, "That lake_id is already used in another dataset.")
                return self._shown(r)
            values = self._checked(self._dataset(dataset), values)
            at = now()
            self._bulk("records", [dict(lake_id=lake_id, dataset=dataset, data=values, app_at={f: at.isoformat() for f in values}, version=1, deleted=False, created_at=at, updated_at=at)])
            self._log([dict(changed_at=at, actor=actor, source="app", action="insert", dataset=dataset, lake_id=lake_id, before={}, after=values)])
        return self.get(lake_id)

    def edit(self, lake_id, values, actor, version=None):
        with self._transaction():
            r = self._live(lake_id, version)
            self._checked(self._dataset(r["dataset"]), values)
            self._change(r, {f: v for f, v in values.items() if r["data"].get(f) != v}, actor, "update")
        return self.get(lake_id)

    def _live(self, lake_id, version):
        r = self._record(lake_id)
        if r["deleted"]:
            raise LakeError(410, "This record is deleted. Restore it first.")
        if version is not None and version != r["version"]:
            raise LakeError(409, f"Someone changed this record first. It is now version {r['version']}.")
        return r

    def _change(self, r, after, actor, action):
        if not after:
            return
        at = now()
        before = {f: r["data"].get(f) for f in after}
        self.con.execute("UPDATE records SET data = ?, app_at = ?, version = version + 1, updated_at = ? WHERE lake_id = ?",
                         [dumps(r["data"] | after), dumps(r["app_at"] | {f: at.isoformat() for f in after}), at, r["lake_id"]])
        self._log([dict(changed_at=at, actor=actor, source="app", action=action, dataset=r["dataset"], lake_id=r["lake_id"], before=before, after=after)])

    def delete(self, lake_id, actor, version=None):
        with self._transaction():
            self._flag(self._live(lake_id, version), True, actor, "delete")

    def restore(self, lake_id, actor):
        with self._transaction():
            r = self._record(lake_id)
            if not r["deleted"]:
                raise LakeError(409, "This record is not deleted.")
            self._flag(r, False, actor, "restore")
        return self.get(lake_id)

    def _flag(self, r, deleted, actor, action):
        at = now()
        self.con.execute("UPDATE records SET deleted = ?, version = version + 1, updated_at = ? WHERE lake_id = ?", [deleted, at, r["lake_id"]])
        self._log([dict(changed_at=at, actor=actor, source="app", action=action, dataset=r["dataset"], lake_id=r["lake_id"], before={}, after={})])

    def erase(self, lake_id, actor, delete_files=False):
        """Remove a person's data for good: the record, its history and, if asked, the stored Excel files it came from."""
        with self._transaction():
            r = self._record(lake_id)
            files = self.rows("SELECT DISTINCT f.file_id, f.name FROM sightings s JOIN files f USING (file_id) WHERE s.lake_id = ? ORDER BY f.name", [lake_id])
            if r["excel"]:  # a fingerprint, so the same row is not loaded again from another copy
                self.con.execute("INSERT INTO erased VALUES (?)", [json.dumps(sorted(self._prints(r["excel"])))])
            for table in ("records", "sightings", "conflicts"):
                self.con.execute(f"DELETE FROM {table} WHERE lake_id = ?", [lake_id])
            self.con.execute("UPDATE changes SET before = '{}', after = '{}', action = 'erased' WHERE lake_id = ?", [lake_id])
            if delete_files:
                for f in files:
                    self.con.execute("DELETE FROM set_aside WHERE file_id = ?", [f["file_id"]])
            self._log([dict(changed_at=now(), actor=actor, source="app", action="erase", dataset=r["dataset"], lake_id=lake_id, before={}, after={})])
        self._rewrite()
        if delete_files:
            for f in files:
                for p in (self.folder / "files").glob(f["file_id"] + ".*"):
                    p.unlink()
        return dict(erased=lake_id, originals=[f["name"] for f in files], originals_deleted=delete_files)

    def _rewrite(self):
        """Copy the database to a fresh file and swap it in: DuckDB leaves deleted values in the old file's free space."""
        live, fresh = self.folder / "lake.duckdb", self.folder / "lake.new.duckdb"
        with self.lock:
            fresh.unlink(missing_ok=True)
            self.con.execute(f"ATTACH '{str(fresh).replace(chr(39), chr(39) * 2)}' AS fresh")
            try:
                tables = self.rows("SELECT table_name AS name FROM duckdb_tables() WHERE database_name = current_database() AND schema_name = 'main'")
                for t in tables:
                    self.con.execute(f"CREATE TABLE fresh.main.{q(t['name'])} AS FROM main.{q(t['name'])}")
            finally:
                self.con.execute("DETACH fresh")
            self.con.close()
            try:
                fresh.replace(live)
            finally:
                self.con = duckdb.connect(str(live))
                self.con.execute(SCHEMA)
            for d in self.rows("SELECT name, fields FROM datasets"):
                self._view(d["name"], json.loads(d["fields"]))

    # ---------- conflicts ----------

    def conflicts(self):
        out = self.rows("SELECT c.*, f.name AS file FROM conflicts c LEFT JOIN files f USING (file_id) WHERE resolved_at IS NULL ORDER BY opened_at")
        return [c | dict(app_value=json.loads(c["app_value"]), excel_value=json.loads(c["excel_value"])) for c in out]

    def resolve(self, conflict_id, keep, actor):
        if keep not in ("app", "excel"):
            raise LakeError(422, "keep must be 'app' or 'excel'.")
        with self._transaction():
            lake_id = self._settle(conflict_id, keep, actor)
        return self.get(lake_id)

    def _settle(self, conflict_id, keep, actor):
        found = self.rows("SELECT * FROM conflicts WHERE id = ? AND resolved_at IS NULL", [conflict_id])
        if not found:
            raise LakeError(404, "No open conflict with that id.")
        c = found[0]
        if keep == "excel" and c["field"] == "_row":
            self._flag(self._live(c["lake_id"], None), True, actor, "delete")
        elif keep == "excel":
            self._change(self._live(c["lake_id"], None), {c["field"]: json.loads(c["excel_value"])}, actor, "resolve")
        self.con.execute("UPDATE conflicts SET resolved_at = ?, resolved_by = ?, kept = ? WHERE id = ?", [now(), actor, keep, conflict_id])
        return c["lake_id"]

    # ---------- reading ----------

    @staticmethod
    def _shown(r):
        return dict(lake_id=r["lake_id"], dataset=r["dataset"], version=r["version"], deleted=r["deleted"], updated_at=r["updated_at"], sheet=r.get("excel_sheet"), row=r.get("excel_row"), data=r["data"])

    def get(self, lake_id):
        return self._shown(self._record(lake_id))

    def history(self, lake_id):
        out = self.rows("SELECT c.seq, c.changed_at, c.actor, c.source, c.action, c.before, c.after, f.name AS file, c.sheet, c.row FROM changes c LEFT JOIN files f USING (file_id) WHERE lake_id = ? ORDER BY seq", [lake_id])
        if not out:
            raise LakeError(404, "No record with that lake ID.")
        return [c | dict(before=json.loads(c["before"]), after=json.loads(c["after"])) for c in out]

    def records(self, dataset, limit=100, offset=0, where=None, as_of=None):
        fields = self._dataset(dataset)["fields"]
        if unknown := set(where or {}) - set(fields):
            raise LakeError(422, f"{dataset} has no field called {', '.join(sorted(unknown))}.")
        if as_of:
            return self._as_of(dataset, as_of, limit, offset, where or {})
        sql, args = "FROM records WHERE dataset = ? AND NOT deleted", [dataset]
        for f, v in (where or {}).items():
            sql += " AND lower(data->>?) = lower(?)"
            args += [f'$."{f}"', v]
        with self.lock:
            total = self.rows(f"SELECT count(*) AS n {sql}", args)[0]["n"]
            page = self.rows(f"SELECT * {sql} ORDER BY created_at, excel_row, lake_id LIMIT ? OFFSET ?", [*args, limit, offset])
        return dict(total=total, records=[self._shown(r | dict(data=json.loads(r["data"]))) for r in page])

    def _as_of(self, dataset, when, limit, offset, where):
        """shortcut: replays the dataset's whole history in memory; add saved snapshots if histories grow past a few million changes."""
        state = {}
        for c in self.rows("SELECT lake_id, action, after, changed_at FROM changes WHERE dataset = ? AND changed_at <= ? ORDER BY seq", [dataset, when]):
            if c["action"] in ("erased", "erase"):
                state.pop(c["lake_id"], None)
                continue
            r = state.setdefault(c["lake_id"], dict(lake_id=c["lake_id"], dataset=dataset, version=0, deleted=False, data={}))
            r["data"] |= json.loads(c["after"])
            r["version"] += 1
            r["updated_at"] = c["changed_at"]
            r["deleted"] = c["action"] == "delete" or (r["deleted"] and c["action"] != "restore")
        found = [r for r in state.values() if not r["deleted"] and all(str(r["data"].get(f, "")).lower() == v.lower() for f, v in where.items())]
        return dict(total=len(found), records=found[offset:offset + limit])

    def feed(self, since=0, limit=500):
        """Every change after a number. An app remembers the last number it handled and asks again from there."""
        out = self.rows("SELECT seq, changed_at, actor, source, action, dataset, lake_id, before, after FROM changes WHERE seq > ? ORDER BY seq LIMIT ?", [since, limit])
        return dict(last=out[-1]["seq"] if out else since, changes=[c | dict(before=json.loads(c["before"]), after=json.loads(c["after"])) for c in out])

    def files(self):
        return [f | dict(summary=json.loads(f["summary"])) for f in self.rows("SELECT * FROM files ORDER BY added_at")]

    def catalog(self, search=None):
        out = []
        with self.lock:
            for d in self.rows("SELECT * FROM datasets ORDER BY name"):
                fields = json.loads(d["fields"])
                total = self.rows("SELECT count(*) AS n FROM records WHERE dataset = ? AND NOT deleted", [d["name"]])[0]["n"]
                counts = self.rows("SELECT " + ", ".join(f"count({q(f)}) AS {q(f)}" for f in fields) + f" FROM data.{q(d['name'])}")[0]
                sources = [r["name"] for r in self.rows("SELECT DISTINCT f.name FROM records r JOIN sightings s USING (lake_id) JOIN files f USING (file_id) WHERE r.dataset = ? ORDER BY 1", [d["name"]])]
                item = dict(name=d["name"], records=total, needs_check=d["needs_check"], notes=json.loads(d["notes"]), files=sources,
                            fields=[dict(name=f, type=t, filled=round(counts[f] / total, 3) if total else 0) for f, t in fields.items()])
                text = " ".join([d["name"], *sources, *(f"{f} {t}" for f, t in fields.items())]).lower().replace("_", " ")
                if not search or all(w in text for w in search.lower().replace("_", " ").split()):
                    out.append(item)
        return out

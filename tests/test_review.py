import io
import json
import threading
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import openpyxl
import pytest
from fastapi.testclient import TestClient

from sheetlake.api import make_app
from sheetlake.rows import train
from test_lake import HEAD, KEY, OLD, book, row

AGENT = "a" * 20


@pytest.fixture(scope="module")
def model():
    return train()


@pytest.fixture
def web(tmp_path, model):
    with TestClient(make_app(tmp_path, KEY, model, None, AGENT)) as w:
        yield w


def send(web, name, data, day=0):
    r = web.post("/files", params={"name": name, "modified": (OLD + timedelta(day)).isoformat()}, content=data, headers={"Authorization": f"Bearer {KEY}"})
    assert r.status_code == 200, r.text
    return r.json()


def ask(web, method, path, body=None, key=AGENT, want=200):
    r = web.request(method, path, json=body, headers={"Authorization": f"Bearer {key}", "X-Actor": "agent"})
    assert r.status_code == want, r.text
    return r.json() if r.content else None


def bare(rows, tab="Stock"):
    wb = openpyxl.Workbook()
    wb.active.title = tab
    for r in rows:
        wb.active.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


ITEMS = [[f"Item {i}", i * 3, i * 10.5] for i in range(1, 13)]


def test_agent_names_a_table_and_the_lake_remembers(web):
    send(web, "a.xlsx", bare(ITEMS))
    (x,) = ask(web, "GET", "/issues")["issues"]
    seen = ask(web, "GET", f"/issues/{x['id']}")["evidence"][0]
    assert x["kind"] == "table" and seen["heading_row"] is None and seen["excel_rows"][0]["cells"] == {"A": "Item 1", "B": "3", "C": "10.5"}
    fix = {"heading_row": None, "names": {"A": "item", "B": "Quantity", "C": "price"}}
    tried = ask(web, "POST", f"/issues/{x['id']}/fix", fix | {"preview": True})
    assert tried["totals"] == {"quantity": 234, "price": 819.0} and tried["left_out"] == []
    assert ask(web, "GET", "/issues")["counts"] == {"open": 1}  # a preview changes nothing
    before = ask(web, "GET", "/changes", key=KEY)["last"]
    assert ask(web, "POST", f"/issues/{x['id']}/fix", fix)["records"] == 12
    assert ask(web, "GET", "/issues")["issues"] == []
    after = [c["action"] for c in ask(web, "GET", f"/changes?since={before}", key=KEY)["changes"]]
    assert after == ["erase"] * 12 + ["insert"] * 12  # an app that already copied the wrong reading is told
    send(web, "b.xlsx", bare([*ITEMS, ["Item 13", 1, 2.5]]), 1)
    (d,) = ask(web, "GET", "/datasets", key=KEY)
    assert d["records"] == 13 and {f["name"] for f in d["fields"]} == {"item", "quantity", "price"} and not d["needs_check"]


def test_a_wrong_heading_is_moved_and_no_row_vanishes(web, monkeypatch):
    from sheetlake import lake as module
    real = module.find_tables

    def wrong(grid, merges, model):  # pretend that the engine took a data row for the heading
        tables, skipped = real(grid, merges, model)
        for t in tables:
            t.header_row, t.confidence, t.names, t.rows = 6, 0.4, [str(v) for v in grid[6]], [r for r in t.rows if r > 6]
        return tables, skipped
    monkeypatch.setattr(module, "find_tables", wrong)
    data = [["Payments list"], [], HEAD, *(row(i) for i in range(1, 21))]
    send(web, "a.xlsx", bare(data, "Payments"))
    (x,) = ask(web, "GET", "/issues")["issues"]
    done = ask(web, "POST", f"/issues/{x['id']}/fix", {"heading_row": 3})
    assert (done["records_before"], done["records"], done["left_out_rows"], done["totals"]["amount"]) == (16, 20, 0, 21000)
    send(web, "b.xlsx", bare([*data, row(21)], "Payments"), 1)  # the engine is still wrong, but the lake now knows better
    assert [d["records"] for d in ask(web, "GET", "/datasets", key=KEY)] == [21] and ask(web, "GET", "/issues")["issues"] == []
    cut = ask(web, "GET", "/issues?status=closed")["issues"]
    assert cut == []


def test_two_versions_are_joined_with_renamed_columns(web):
    send(web, "a.xlsx", book([row(i) for i in range(1, 31)], "Sheet1"))
    other = ["S No", "Date", "Client name", "Mobile No", "Amount", "Paid via"]
    send(web, "b.xlsx", book([row(i) for i in range(1, 36)], "Sheet1", other), 1)
    (x,) = ask(web, "GET", "/issues")["issues"]
    assert x["kind"] == "same" and len(ask(web, "GET", f"/issues/{x['id']}")["evidence"]) == 2
    change = {"join": True, "names": {"client_name": "customer", "paid_via": "bank"}}
    assert ask(web, "POST", f"/issues/{x['id']}/fix", change | {"preview": True})["rows_in_both"] == 30
    done = ask(web, "POST", f"/issues/{x['id']}/fix", change)
    assert (done["records"], done["records_before"], done["totals"]["amount"]) == (35, {"b_sheet1": 30 + 5, "a_sheet1": 30}, 63000)
    t = send(web, "c.xlsx", book([row(i) for i in range(1, 38)], "Sheet1", other), 2)["tables"][0]
    assert (t["dataset"], t["new"], t["already_known"]) == ("a_sheet1", 2, 35)
    one = ask(web, "GET", "/datasets/a_sheet1/records?customer=person 33", key=KEY)["records"][0]
    assert ask(web, "POST", f"/records/{one['lake_id']}/erase", key=KEY)["originals"] == ["b.xlsx", "c.xlsx"]  # still known where it came from


def test_what_an_agent_may_not_do(web):
    rows = [row(i) for i in range(1, 21)]
    send(web, "a.xlsx", book(rows))
    ids = {r["data"]["customer"]: r["lake_id"] for r in ask(web, "GET", "/datasets/payments/records", key=KEY)["records"]}
    ask(web, "PATCH", f"/records/{ids['Person 1']}", {"data": {"amount": 7, "bank": "Hdfc Bank"}}, KEY)
    rows[0] = row(1, Amount=8, Bank="HDFC Bk")
    send(web, "b.xlsx", book(rows[:-1]), 9999)
    found = {(x["kind"], x.get("field")): x["id"] for x in ask(web, "GET", "/issues")["issues"]}
    assert set(found) == {("values", "amount"), ("values", "bank"), ("rows", "_row")}
    ask(web, "POST", f"/issues/{found['values', 'amount']}/fix", {"keep": "excel"}, want=403)
    ask(web, "POST", f"/issues/{found['rows', '_row']}/fix", {"keep": "excel"}, want=403)
    assert ask(web, "POST", f"/issues/{found['values', 'bank']}/fix", {"keep": "app"})["settled"] == 1
    for method, path in (("GET", "/datasets"), ("GET", "/files"), ("GET", "/changes"), ("GET", f"/records/{ids['Person 1']}"), ("DELETE", f"/records/{ids['Person 1']}"), ("POST", f"/records/{ids['Person 1']}/erase"), ("GET", "/conflicts")):
        ask(web, method, path, want=401)
    ask(web, "POST", f"/issues/{found['values', 'amount']}/fix", {"keep": "excel"}, KEY)  # a person may
    assert ask(web, "GET", f"/records/{ids['Person 1']}", key=KEY)["data"]["amount"] == 8


def test_fixing_never_overwrites_what_people_changed(web):
    send(web, "a.xlsx", bare(ITEMS))
    (x,) = ask(web, "GET", "/issues")["issues"]
    one = ask(web, "GET", "/datasets/stock/records", key=KEY)["records"][0]
    ask(web, "PATCH", f"/records/{one['lake_id']}", {"data": {"column_b": 99}}, KEY)
    assert "Flag it" in ask(web, "POST", f"/issues/{x['id']}/fix", {"names": {"A": "item"}}, want=409)["detail"]
    assert ask(web, "GET", f"/records/{one['lake_id']}", key=KEY)["data"]["column_b"] == 99


def test_flags_reach_a_person(web, monkeypatch):
    got = []

    class Channel(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"])))["text"])
            self.send_response(200)
            self.end_headers()

        def log_message(self, *_):
            pass
    server = HTTPServer(("127.0.0.1", 0), Channel)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    send(web, "a.xlsx", bare(ITEMS))
    (x,) = ask(web, "GET", "/issues")["issues"]
    question = {"question": "In a.xlsx, tab Stock, is column B the quantity in stock or the quantity sold?"}
    assert ask(web, "POST", f"/issues/{x['id']}/flag", question)["alerted"] is False  # no address set: say so
    monkeypatch.setenv("LAKE_ALERT_URL", f"http://127.0.0.1:{server.server_port}")
    assert ask(web, "POST", f"/issues/{x['id']}/flag", question)["alerted"] is True and "sold?" in got[0]
    server.shutdown()
    assert ask(web, "GET", "/issues")["issues"] == []
    (f,) = ask(web, "GET", "/issues?status=flagged")["issues"]
    assert f["note"] == question["question"] and f["by"] == "agent"
    ask(web, "POST", f"/issues/{x['id']}/fix", {"names": {"A": "item", "B": "sold", "C": "price"}}, KEY)
    assert ask(web, "GET", "/issues?status=flagged")["issues"] == []


def test_bad_fixes_are_refused_and_change_nothing(web):
    send(web, "a.xlsx", bare(ITEMS))
    (x,) = ask(web, "GET", "/issues")["issues"]
    for body in ({"columns": "Z:A"}, {"columns": "A:ZZ"}, {"heading_row": 500}, {"heading_row": 0}, {"names": {"Q": "x"}}, {"names": {"1": "x"}}, {"join": True}, {"keep": "app"}, {"nonsense": 1}, {"heading_row": 11, "last_row": 11}):
        ask(web, "POST", f"/issues/{x['id']}/fix", body, want=422)
    assert ask(web, "GET", "/datasets", key=KEY)[0]["records"] == 12 and ask(web, "GET", "/issues")["counts"] == {"open": 1}


def test_a_total_is_cut_off_kept_aside_and_asked_about(web):
    send(web, "a.xlsx", bare([*ITEMS, [None, 999, 700]]))
    (x,) = ask(web, "GET", "/issues")["issues"]
    body = {"names": {"A": "item", "B": "quantity"}, "columns": "A:B", "last_row": 12, "question": "In a.xlsx, tab Stock, why is the total 999 and not 234?"}
    done = ask(web, "POST", f"/issues/{x['id']}/fix", body)
    assert (done["records"], done["totals"], done["left_out_rows"]) == (12, {"quantity": 234}, 13)
    assert done["left_out"][-1] == {"row": 13, "cells": {"B": "999", "C": "700"}} and done["left_out"][0] == {"row": 1, "cells": {"C": "10.5"}}
    (f,) = ask(web, "GET", "/issues?status=flagged")["issues"]
    assert f["kind"] == "question" and "999" in f["problem"]
    ask(web, "POST", f"/issues/{f['id']}/close", {"why": "The total is old."}, KEY)
    assert ask(web, "GET", "/issues?status=all")["issues"] == []


def test_pieces_of_one_table_are_put_together_and_notes_set_aside(web):
    left = {r: [f"Item {r}", r] for r in range(1, 13)}
    right = {r: [r * 2, f"note {r}"] for r in range(9, 25)}  # lower down, after an empty column: read as a second table
    send(web, "a.xlsx", bare([[*left.get(r, [None, None]), None, *right.get(r, [None, None])] for r in range(1, 25)]))
    (sheet,) = ask(web, "GET", "/issues")["issues"]  # one sheet is one piece of work
    issues = [sheet, *sheet["also"]]
    assert len(issues) == 2 and ask(web, "GET", "/issues")["counts"] == {"open": 2}
    seen = ask(web, "GET", f"/issues/{issues[0]['id']}")["evidence"][0]
    assert [s["dataset"] for s in seen["same_sheet"]] == [issues[1]["dataset"]]
    tried = ask(web, "POST", f"/issues/{issues[1]['id']}/fix", {"not_a_table": True, "preview": True})
    assert tried["left_out_rows"] == tried["records_before"] > 0
    done = ask(web, "POST", f"/issues/{issues[0]['id']}/fix", {"heading_row": None, "columns": "A:E", "names": {"A": "item", "B": "qty", "D": "twice", "E": "note"}, "replaces": [issues[1]["dataset"]]})
    assert (done["records"], done["left_out"]) == (24, []) and ask(web, "GET", "/issues")["issues"] == []
    assert len(ask(web, "GET", "/datasets", key=KEY)) == 1


def test_one_answer_can_cover_a_whole_sheet(web):
    left, right = {r: [f"Item {r}", r] for r in range(1, 13)}, {r: [r * 2, f"note {r}"] for r in range(9, 25)}
    send(web, "a.xlsx", bare([[*left.get(r, [None, None]), None, *right.get(r, [None, None])] for r in range(1, 25)]))
    (x,) = ask(web, "GET", "/issues")["issues"]
    also = [a["id"] for a in x["also"]]
    ask(web, "POST", f"/issues/{x['id']}/flag", {"question": "What do the columns in a.xlsx, tab Stock, mean?", "also": ["nope"]}, want=404)
    assert ask(web, "GET", "/issues")["counts"] == {"open": 2}  # all or nothing
    ask(web, "POST", f"/issues/{x['id']}/flag", {"question": "What do the columns in a.xlsx, tab Stock, mean?", "also": also})
    (f,) = ask(web, "GET", "/issues?status=flagged")["issues"]
    assert len(f["also"]) == 1
    ask(web, "POST", f"/issues/{x['id']}/close", {"why": "They are fine.", "also": also}, KEY)
    assert ask(web, "GET", "/issues?status=all")["issues"] == []


def test_tabs_with_the_same_columns_are_one_question(web):
    wb = openpyxl.Workbook()
    for n, name in enumerate(("Pune", "Goa", "Agra", "Staff")):
        ws = wb.active if n == 0 else wb.create_sheet()
        ws.title = name
        ws.append(["Shop", "Sales in lakhs", "Visits"] if name != "Staff" else ["Person", "Pay in lakhs", "Days"])
        for i in range(1, 9):
            ws.append([f"{name} {i}", i * 2.5 + n * 100, i * 7 + n * 50])
    out = io.BytesIO()
    wb.save(out)
    send(web, "shops.xlsx", out.getvalue())
    got = ask(web, "GET", "/issues")
    tables = [x for x in got["issues"] if x["kind"] == "table"]
    assert sorted(sorted([x["sheet"], *(a["sheet"] for a in x.get("also", []))]) for x in tables) == [["shops.xlsx / Agra", "shops.xlsx / Goa", "shops.xlsx / Pune"], ["shops.xlsx / Staff"]]
    shops = next(x for x in tables if "also" in x)
    ask(web, "POST", f"/issues/{shops['id']}/close", {"why": "Lakhs are right.", "also": [a["id"] for a in shops["also"]]})
    assert [x["sheet"] for x in ask(web, "GET", "/issues")["issues"] if x["kind"] == "table"] == ["shops.xlsx / Staff"]

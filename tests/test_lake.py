import io
from datetime import datetime, timedelta

import openpyxl
import pytest
from fastapi.testclient import TestClient

from sheetlake.api import make_app
from sheetlake.lake import Lake, LakeError, now
from sheetlake.rows import train

HEAD = ["S No", "Date", "Customer", "Mobile No", "Amount", "Bank"]
OLD, KEY = datetime(2026, 1, 1), "k" * 20


@pytest.fixture(scope="session")
def model():
    return train()


@pytest.fixture
def lake(tmp_path, model):
    x = Lake(tmp_path / "lake", model)
    yield x
    x.close()


def row(i, **change):
    r = dict(zip(HEAD, [i, datetime(2025, 1, i % 28 + 1), f"Person {i}", 9000000000 + i, i * 100, "HDFC"])) | change
    return list(r.values())


def book(rows, sheet="Payments", head=HEAD):
    wb = openpyxl.Workbook()
    wb.active.title = sheet
    for r in [head, *rows]:
        wb.active.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def find(lake, **where):
    return lake.records("payments", 1000, 0, where)["records"]


def test_newer_version_adds_only_what_is_new(lake):
    a = lake.add_file("jan.xlsx", book([row(i) for i in range(1, 31)]), "asha", OLD)
    assert a["tables"][0]["new"] == 30
    again = lake.add_file("jan copy.xlsx", book([row(i) for i in range(1, 31)]) , "asha", OLD)
    assert again["already_loaded"] or again["tables"][0]["already_known"] == 30
    newer = [row(i) for i in range(1, 36)]
    newer[4] = row(5, Bank="ICICI")
    t = lake.add_file("feb.xlsx", book(newer, "Payments Feb"), "asha", OLD + timedelta(30))["tables"][0]
    assert (t["dataset"], t["new"], t["changed"], t["already_known"]) == ("payments", 5, 1, 29)
    assert lake.records("payments")["total"] == 35 and find(lake, customer="person 5")[0]["data"]["bank"] == "ICICI"
    assert lake.con.execute("SELECT sum(amount) FROM data.payments").fetchall()[0][0] == sum(range(1, 36)) * 100


def test_app_edit_survives_old_and_unchanged_excel(lake):
    rows = [row(i) for i in range(1, 21)]
    lake.add_file("a.xlsx", book(rows), modified=OLD)
    r = find(lake, customer="Person 7")[0]
    lake.edit(r["lake_id"], {"mobile_no": "9111111111"}, "ravi", 1)
    rows[1] = row(2, Bank="Cash")
    lake.add_file("older.xlsx", book(rows), modified=OLD - timedelta(5))
    assert find(lake, customer="Person 2")[0]["data"]["bank"] == "HDFC"  # an older file changes nothing
    lake.add_file("later.xlsx", book([*rows, row(21)]), modified=now() + timedelta(1))
    assert lake.get(r["lake_id"])["data"]["mobile_no"] == "9111111111" and lake.conflicts() == []  # Excel only repeated its old value
    rows[6] = row(7, **{"Mobile No": 9222222222})
    lake.add_file("changed.xlsx", book([*rows, row(21)]), modified=now() + timedelta(2))
    (c,) = lake.conflicts()
    assert (c["app_value"], c["excel_value"]) == ("9111111111", "9222222222") and lake.get(r["lake_id"])["data"]["mobile_no"] == "9111111111"
    lake.resolve(c["id"], "excel", "owner")
    assert lake.get(r["lake_id"])["data"]["mobile_no"] == "9222222222" and lake.conflicts() == []
    assert [h["action"] for h in lake.history(r["lake_id"])] == ["insert", "update", "resolve"]


def test_time_travel_delete_restore_and_feed(lake):
    lake.add_file("a.xlsx", book([row(i) for i in range(1, 11)]), modified=OLD)
    r = find(lake, customer="Person 3")[0]
    before = now()
    lake.edit(r["lake_id"], {"amount": 999, "follow_up": "call back"}, "ravi")
    lake.delete(r["lake_id"], "ravi")
    assert lake.records("payments")["total"] == 9
    past = lake.records("payments", where={"customer": "Person 3"}, as_of=before)
    assert past["total"] == 1 and past["records"][0]["data"]["amount"] == 300 and "follow_up" not in past["records"][0]["data"]
    lake.add_file("b.xlsx", book([row(i) for i in range(1, 13)]), modified=now() + timedelta(1))
    assert lake.records("payments")["total"] == 11  # the deleted one does not come back
    assert lake.restore(r["lake_id"], "ravi")["data"]["amount"] == 999
    feed = lake.feed(10)
    assert [c["action"] for c in feed["changes"]] == ["update", "delete", "insert", "insert", "restore"] and lake.feed(feed["last"])["changes"] == []


def test_erase_removes_values_and_blocks_reload(lake):
    rows = [row(i) for i in range(1, 11)]
    lake.add_file("a.xlsx", book(rows), modified=OLD)
    r = find(lake, customer="Person 4")[0]
    lake.edit(r["lake_id"], {"note": "zzmarkerzz"}, "ravi")
    lake.con.execute("CHECKPOINT")
    on_disk = lambda: any(b"zzmarkerzz" in p.read_bytes() for p in lake.folder.glob("lake*"))
    assert on_disk()
    assert lake.erase(r["lake_id"], "owner", delete_files=True)["originals"] == ["a.xlsx"]
    assert not on_disk() and lake.con.execute("SELECT count(*) FROM data.payments").fetchall()[0][0] == 9
    assert not list((lake.folder / "files").iterdir())
    assert "Person 4" not in str(lake.rows("SELECT * FROM changes") + lake.rows("SELECT * FROM records"))
    assert lake.add_file("b.xlsx", book([*rows, row(11)]), modified=now())["tables"][0]["blocked"] == 1
    assert find(lake, customer="Person 4") == []


def test_checks_and_failed_files(lake):
    lake.add_file("a.xlsx", book([row(i) for i in range(1, 11)]), modified=OLD)
    r = find(lake, customer="Person 1")[0]
    for values, status in [({"amount": "lots"}, 422), ({"date": "31-12-2026"}, 422), ({"Bad Name": 1}, 422), ({}, 422)]:
        with pytest.raises(LakeError) as e:
            lake.edit(r["lake_id"], values, "x")
        assert e.value.status == status
    lake.edit(r["lake_id"], {"bank": "Cash"}, "x", 1)
    with pytest.raises(LakeError) as e:
        lake.edit(r["lake_id"], {"bank": "ICICI"}, "y", 1)
    assert e.value.status == 409
    with pytest.raises(LakeError):
        lake.add_file("bad.xlsx", b"nonsense")
    assert [f["status"] for f in lake.files()] == ["loaded", "failed"] and lake.records("payments")["total"] == 10


def test_different_sheets_stay_apart_and_data_survives_restart(tmp_path, model):
    a = Lake(tmp_path / "x", model)
    a.add_file("a.xlsx", book([row(i) for i in range(1, 11)], "Bookings"), modified=OLD)
    a.add_file("b.xlsx", book([row(i) for i in range(50, 61)], "Registrations"), modified=OLD)
    a.close()
    b = Lake(tmp_path / "x", model)
    assert [(d["name"], d["records"]) for d in b.catalog()] == [("bookings", 10), ("registrations", 11)]
    assert len(b.catalog("phone")) == 2 and b.catalog("salary") == []
    b.close()


def test_api(tmp_path, model):
    with pytest.raises(SystemExit):
        make_app(tmp_path, "short")
    with TestClient(make_app(tmp_path / "x", KEY, model)) as web:
        assert web.get("/health").json() == {"ok": True} and web.get("/datasets").status_code == 401
        web.headers = {"Authorization": f"Bearer {KEY}", "X-Actor": "asha"}
        up = web.post("/files", params={"name": "../../etc/a.xlsx", "modified": "2026-01-01T00:00:00+05:30"}, content=book([row(i) for i in range(1, 11)]))
        assert up.status_code == 200 and up.json()["name"] == "a.xlsx"
        one = web.get("/datasets/payments/records", params={"customer": "person 2"}).json()["records"][0]
        assert web.patch(f"/records/{one['lake_id']}", json={"data": {"bank": "Cash"}, "version": 1}).json()["version"] == 2
        assert web.get(f"/records/{one['lake_id']}/history").json()[-1]["actor"] == "asha"
        assert web.post("/datasets/payments/records", json={"data": {"customer": "New", "amount": 5}}).status_code == 201
        assert web.get("/datasets/payments/records", params={"nope": 1}).status_code == 422
        assert web.delete(f"/records/{one['lake_id']}").status_code == 204 and web.patch(f"/records/{one['lake_id']}", json={"data": {"bank": "x"}}).status_code == 410
        assert web.post("/files", params={"name": "a.txt"}, content=b"x").status_code == 415


def test_rows_missing_from_the_newest_sheet_go_to_review_in_either_order(tmp_path, model):
    old, new = [row(i) for i in range(1, 21)], [row(i) for i in range(1, 23) if i != 9]
    for order in ([(old, 0), (new, 1)], [(new, 1), (old, 0)]):
        x = Lake(tmp_path / str(order[0][1]), model)
        for rows, day in order:
            x.add_file(f"{day}.xlsx", book([*rows, [None, None, None, None, 0, 0]]), modified=OLD + timedelta(day))
        (c,) = x.conflicts()
        assert c["field"] == "_row" and x.get(c["lake_id"])["data"]["customer"] == "Person 9" and x.records("payments")["total"] == 22
        x.resolve(c["id"], "excel", "owner")
        assert x.records("payments")["total"] == 21 and x.conflicts() == []
        x.close()


def test_a_rewritten_column_updates_rows_instead_of_doubling_them(lake):
    lake.add_file("a.xlsx", book([row(i) for i in range(1, 31)]), modified=OLD)
    t = lake.add_file("b.xlsx", book([row(i, Bank="HDFC BANK") for i in range(1, 31)], "Other name"), modified=OLD + timedelta(1))["tables"][0]
    assert (t["dataset"], t["new"], t["changed"]) == ("payments", 0, 30)


def test_erased_row_stays_out_when_the_next_copy_is_slightly_different(lake):
    rows = [row(i) for i in range(1, 11)]
    lake.add_file("a.xlsx", book(rows), modified=OLD)
    lake.erase(find(lake, customer="Person 4")[0]["lake_id"], "owner")
    rows[3] = row(4, Bank="ICICI")
    assert lake.add_file("b.xlsx", book(rows), modified=now())["tables"][0]["blocked"] == 1 and lake.records("payments")["total"] == 9


def test_tabs_of_one_workbook_are_not_merged_unless_copied(lake):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for tab, change in (("Hyderabad", 0), ("Vizag", 7), ("Hyderabad (2)", 0)):
        ws = wb.create_sheet(tab)
        for r in [HEAD, *(row(i, Amount=i * 100 + (change if i > 12 else 0)) for i in range(1, 21))]:
            ws.append(r)
    for day in (0, 1):
        out = io.BytesIO()
        wb["Vizag"]["F2"] = f"Bank {day}"
        wb.save(out)
        lake.add_file(f"{day}.xlsx", out.getvalue(), modified=OLD + timedelta(day))
        assert {d["name"]: d["records"] for d in lake.catalog()} == {"hyderabad": 20, "vizag": 20}
    assert lake.records("vizag", where={"customer": "Person 1"})["records"][0]["data"]["bank"] == "Bank 1"


def test_undated_repeats_in_another_month_are_kept_and_asked_about(lake):
    month = lambda *extra: [["Rent", 5000, "Bank"], ["Net", 900, "Cash"], *([f"{e} {i}", i * 10 + 1, "Cash"] for e in extra for i in range(1, 9))]
    for tab, extra in (("Jan", "a"), ("Feb", "b")):
        lake.add_file(f"{tab}.xlsx", book(month(extra), f"Costs {tab}", ["Item", "Amount", "Mode"]), modified=OLD)
    assert [d["records"] for d in lake.catalog()] == [20] and len(lake.conflicts()) == 2


def test_times_and_amounts_are_not_altered(lake):
    from datetime import time
    head = ["Item", "Balance", "Seen at", "Shift", "Done"]
    lake.add_file("a.xlsx", book([[f"x{i}", 67088.18082 + i, datetime(2025, 1, i, 14, 30), time(9, i), i % 2 == 0] for i in range(1, 16)], "Meter", head), modified=OLD)
    d = lake.records("meter", where={"item": "x3"})["records"][0]["data"]
    assert d == {"item": "x3", "balance": 67091.18082, "seen_at": "2025-01-03T14:30:00", "shift": "09:03:00", "done": False}


def test_unnamed_tabs_join_only_when_every_column_agrees(lake):
    lake.add_file("jan.xlsx", book([row(i) for i in range(1, 11)], "Sheet1"), modified=OLD)
    lake.add_file("feb.xlsx", book([row(i) for i in range(50, 61)], "Sheet1"), modified=OLD)
    lake.add_file("staff.xlsx", book([row(i) for i in range(80, 91)], "Sheet1", [*HEAD[:5], "Role"]), modified=OLD)
    assert sorted(d["records"] for d in lake.catalog()) == [11, 21]


def test_a_combined_sheet_split_into_tabs_later_is_not_counted_twice(lake):
    lake.add_file("all.xlsx", book([row(i) for i in range(1, 41)], "All sales"), modified=OLD)
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for tab, some in (("Booked", range(1, 19)), ("Registered", range(19, 41))):
        ws = wb.create_sheet(tab)
        for r in [HEAD, *map(row, some)]:
            ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    lake.add_file("split.xlsx", out.getvalue(), modified=OLD + timedelta(1))
    assert [d["records"] for d in lake.catalog()] == [40] and lake.conflicts() == []

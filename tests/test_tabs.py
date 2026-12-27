import io
from datetime import datetime

import openpyxl

from sheetlake.columns import number
from sheetlake.engine import slug
from sheetlake.tables import CHECK
from test_engine import read
from test_lake import KEY
from test_review import AGENT, ask, bare, model, send, web  # noqa: F401 (fixtures)

HEAD = ["Date", "Client", "Mode", "Amount"]


def tabs(**sheets):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def paid(month, *people, n=8):
    return [[datetime(2025, month, i + 1), people[i % len(people)], "Cash" if i % 2 else "Bank", (month * 100 + i) * 10] for i in range(n)]


def records(web, name, **where):
    return ask(web, "GET", f"/datasets/{name}/records?limit=1000&" + "&".join(f"{k}={v}" for k, v in where.items()), key=KEY)["records"]


def issues(web, *kinds):
    return [x for x in ask(web, "GET", "/issues")["issues"] if x["kind"] in kinds]


def test_one_tab_per_branch_becomes_one_list_only_when_somebody_says_so(web):
    pune, goa, delhi = paid(1, "Asha", "Ravi"), paid(2, "Meena"), paid(3, "John")
    goa[0] = pune[0]  # the same payment line in two branches is two payments
    send(web, "a.xlsx", tabs(Pune=[HEAD, *pune], Goa=[HEAD, *goa], Delhi=[HEAD, *delhi]))
    (x,) = issues(web, "tabs")
    assert x["datasets"] == ["pune", "goa", "delhi"] and x["suggest"] == {"tab_field": "tab_name"} and "Pune, Goa and Delhi" in x["problem"]
    assert len(ask(web, "GET", f"/issues/{x['id']}")["evidence"]) == 3
    total = sum(r[3] for r in pune + goa + delhi)
    for change in ({}, {"tab_field": "Not A Name"}, {"tab_field": "client"}, {"tab_field": "branch", "join": True}):
        ask(web, "POST", f"/issues/{x['id']}/fix", change, want=422)
    tried = ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "branch", "preview": True})
    assert tried["records"] == 24 and tried["totals"]["amount"] == total and len(ask(web, "GET", "/datasets", key=KEY)) == 3
    before = ask(web, "GET", "/changes", key=KEY)["last"]
    done = ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "branch"})
    assert done["records"] == 24 and done["totals"]["amount"] == total and done["removed"] == ["goa", "delhi"]
    assert [len(records(web, "pune", branch=b)) for b in ("Pune", "Goa", "Delhi")] == [8, 8, 8] and not issues(web, "tabs", "rows")
    copy = {}  # an app that follows the changes has the same data
    for c in ask(web, "GET", "/changes?limit=5000", key=KEY)["changes"]:
        copy[c["lake_id"]] = {} if c["action"] in ("erase", "erased") else copy.get(c["lake_id"], {}) | c["after"]
    assert before and {i: v for i, v in copy.items() if v} == {r["lake_id"]: r["data"] for r in records(web, "pune")}

    goa[3] = [*goa[3][:3], 55555]  # next month's file: one change, one new row, one new branch
    send(web, "b.xlsx", tabs(Goa=[HEAD, *goa, *paid(4, "Sara", n=1)], Pune=[HEAD, *pune], Delhi=[HEAD, *delhi], Agra=[HEAD, *paid(5, "Uma")]), 30)
    assert [len(records(web, "pune", branch=b)) for b in ("Pune", "Goa", "Delhi")] == [8, 9, 8] and len(records(web, "pune", amount=55555, branch="Goa")) == 1
    (x,) = issues(web, "tabs", "rows")
    assert x["datasets"] == ["pune", "agra"] and x["suggest"] == {"tab_field": "branch"}
    ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "city"}, want=422)
    assert ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "branch"})["records"] == 33 and not issues(web, "tabs", "rows")


def test_branches_with_nearly_the_same_rows_never_swallow_each_other(web):
    pune = paid(1, "Asha", "Ravi", "Meena", n=20)
    goa = [[*r[:3], r[3] + (7 if i > 12 else 0)] for i, r in enumerate(pune)]  # the same customers and dates, some other amounts
    send(web, "a.xlsx", tabs(Pune=[HEAD, *pune], Goa=[HEAD, *goa]))
    (x,) = issues(web, "tabs")
    assert ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "branch"})["records"] == 40
    count = lambda: [len(records(web, "pune", branch=b)) for b in ("Pune", "Goa")]
    assert count() == [20, 20] and not issues(web, "values", "rows")
    ids = {r["lake_id"] for r in records(web, "pune", branch="Pune")}
    send(web, "b.xlsx", tabs(Goa=[HEAD, *goa, pune[15]]), 30)  # Goa alone, with a new line that Pune already has
    assert count() == [20, 21] and ids == {r["lake_id"] for r in records(web, "pune", branch="Pune")}


def test_names_per_dataset_are_only_for_tabs(web):
    send(web, "a.xlsx", bare([[f"Item {i}", i * 3, i * 10.5] for i in range(1, 13)]))
    (x,) = issues(web, "table")
    ask(web, "POST", f"/issues/{x['id']}/fix", {"names": {"A": {"x": "y"}, "B": "qty", "C": "price"}}, want=422)
    send(web, "b.xlsx", tabs(Pay=[HEAD, *paid(1, "Asha")]))
    send(web, "c.xlsx", tabs(Pay=[["Date", "Client", "Kind", "Paid"], *paid(5, "Uma")]), 9)
    (x,) = issues(web, "same")
    ask(web, "POST", f"/issues/{x['id']}/fix", {"join": True, "names": {"kind": {"x": "y"}}}, want=422)
    send(web, "d.xlsx", tabs(Pune=[["Bill", "City", "Total"], *[[f"P{i}", "Pune", i] for i in range(9)]], Goa=[["Bill", "City", "Total"], *[[f"G{i}", "Goa", i] for i in range(9)]]))
    (x,) = issues(web, "tabs")
    assert ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "branch", "names": None})["records"] == 18


def test_different_lists_stay_apart_for_good(web):
    book = lambda n: tabs(Booked=[HEAD, *paid(1, "Asha", n=n)], Cancelled=[HEAD, *paid(2, "Ravi")])
    send(web, "a.xlsx", book(8))
    (x,) = issues(web, "tabs")
    ask(web, "POST", f"/issues/{x['id']}/close", {"why": "two lists"})
    send(web, "b.xlsx", book(9), 30)
    assert not issues(web, "tabs") and {d["name"]: d["records"] for d in ask(web, "GET", "/datasets", key=KEY)} == {"booked": 9, "cancelled": 8}


def test_reworded_and_missing_headings_are_matched_and_remembered(web):
    jan, feb, mar = paid(1, "Asha", "Ravi"), paid(2, "Meena"), paid(3, "John")
    book = lambda feb, mar: tabs(Jan=[HEAD, *jan], Feb=[["Date", "Client Name", "Payment mode", "Amt"], *feb], Mar=mar)
    send(web, "a.xlsx", book(feb, mar))
    (x,) = issues(web, "tabs")
    assert x["suggest"] == {"tab_field": "month", "names": {"feb": {"client_name": "client", "payment_mode": "mode", "amt": "amount"},
                                                           "mar": {"column_a": "date", "column_b": "client", "column_c": "mode", "column_d": "amount"}}}
    done = ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "month"})
    assert done["records"] == 24 and set(done["fields"]) == {"date", "client", "mode", "amount", "month"} and not ask(web, "GET", "/issues")["issues"]
    send(web, "b.xlsx", book([*feb, *paid(6, "Uma", n=1)], [*mar, *paid(7, "Omar", n=2)]), 30)
    assert [d["records"] for d in ask(web, "GET", "/datasets", key=KEY)] == [27] and not ask(web, "GET", "/issues")["issues"]
    assert {r["data"]["month"] for r in records(web, "jan", client="Omar")} == {"Mar"}


def test_an_incentive_is_never_taken_for_a_payment(web):
    body = lambda k: [[datetime(2025, k, i + 1), f"Person {k}{i}", "Pune", k * 1000 + i] for i in range(8)]
    send(web, "a.xlsx", tabs(Booking=[["Date", "Client", "City", "Payment done"], *body(1)], Registration=[["Date", "Client", "City", "Incentive amount"], *body(2)]))
    (x,) = issues(web, "tabs")
    assert "names" not in x["suggest"] and "No match for incentive_amount (Registration)" in x["problem"]
    totals = ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "stage", "preview": True})["totals"]
    assert totals == {"payment_done": 8028, "incentive_amount": 16028}


def test_month_tabs_without_dates_can_keep_their_month(web):
    costs = lambda k: [["Item", "Paid to", "Amount"], *[[f"Thing {k}{i}", f"Shop {i}", k * 100 + i] for i in range(8)]]
    send(web, "a.xlsx", tabs(Jan=costs(1), Feb=costs(2)))
    (x,) = issues(web, "tabs")
    assert x["datasets"] == ["jan"] and "which tab" in x["problem"]
    assert ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "month"})["records"] == 16
    assert len(records(web, "jan", month="Feb")) == 8 and not issues(web, "tabs")
    send(web, "b.xlsx", tabs(Jan=costs(1), Feb=costs(2), Mar=costs(3)), 30)
    assert [len(records(web, "jan", month=m)) for m in ("Jan", "Feb", "Mar")] == [8, 8, 8] and not issues(web, "tabs", "rows")


def test_two_column_tabs_are_not_doubled_by_the_next_file(web):
    costs = lambda k, n=6: [["Item", "Amount"], *[[f"Thing {i}", k * 100 + i] for i in range(n)]]
    send(web, "a.xlsx", tabs(Jan=costs(1), Feb=costs(2)))
    (x,) = issues(web, "tabs")
    ask(web, "POST", f"/issues/{x['id']}/fix", {"tab_field": "month"})
    send(web, "b.xlsx", tabs(Jan=costs(1), Feb=costs(2, 7)), 30)
    assert {d["name"]: d["records"] for d in ask(web, "GET", "/datasets", key=KEY)} == {"jan": 13}


def test_a_summary_and_choices_are_recognised_and_stay_out(web):
    jan, feb = paid(1, "Asha", "Ravi"), paid(2, "Meena")
    book = lambda feb: tabs(Jan=[HEAD, *jan], Feb=[HEAD, *feb], Summary=[["Month", "Amount"], *[[m, sum(r[3] for r in rows)] for m, rows in (("Jan", jan), ("Feb", feb))]],
                            Lists=[["Mode", "Branch"], ["Cash", "Pune"], ["Bank", "Goa"], [None, "Delhi"]])
    send(web, "a.xlsx", book(feb))
    found = {x["role"]: x for x in issues(web, "role", "tabs")}
    assert set(found) == {"a summary", "lists of choices"} and "totals of jan" in found["a summary"]["problem"]
    for x in found.values():
        ask(web, "POST", f"/issues/{x['id']}/fix", {}, want=422)
        assert ask(web, "POST", f"/issues/{x['id']}/fix", {"not_a_table": True})["left_out_rows"] in (2, 3)
    send(web, "b.xlsx", book([*feb, *paid(4, "Uma", n=1)]), 30)
    assert {d["name"]: d["records"] for d in ask(web, "GET", "/datasets", key=KEY)} == {"jan": 17} and not ask(web, "GET", "/issues")["issues"]


def test_forms_are_told_from_two_tabs_about_the_same_ids(web):
    form = lambda n, i: [["Name", n], ["City", "Pune"], ["Joined", datetime(2024, 1, i + 1)], ["Salary", 20000 + i * 500]]
    send(web, "forms.xlsx", tabs(**{n: form(n, i) for i, n in enumerate(["Asha", "Ravi", "Meena"])}))
    (x,) = issues(web, "role", "tabs")
    assert x["role"] == "forms" and len(x["datasets"]) == 3
    ask(web, "POST", f"/issues/{x['id']}/flag", {"question": "Can these forms become one list?"})
    codes = [f"C{i}" for i in range(20)]
    send(web, "parts.xlsx", tabs(People=[["Code", "Client"], *[[c, f"Person {i}"] for i, c in enumerate(codes)]], Money=[["Code", "Balance"], *[[c, i * 10] for i, c in enumerate(codes)]]))
    assert not issues(web, "role", "tabs")
    links = ask(web, "GET", "/blueprint", key=KEY)["links"]
    assert any({x["dataset"], x["to_dataset"]} == {"people", "money"} for x in links)


def test_indian_headings_and_amounts(tmp_path, model):
    assert slug("राशि / Amount") == "राशि_amount" and slug("మొత్తం") == "మొత్తం" and slug("A  b--c__d") == "a_b_c__d"
    assert [number(v) for v in ("5 lakh", "₹ 1.1 lakhs", "2 crore", "Rs. 1,50,000/-", "5 L", "10k", "500 Cr", "00 lakh")] == [500000, 110000, 20000000, 150000, None, None, None, None]
    rows = [[f"Person {i}", "Pune", v] for i, v in enumerate(["10k", "1.5L", "7k", "9k", "3k", "2k"])]
    t, _, _ = read(tmp_path / "a.xlsx", model, [["Name", "City", "Amount"], *rows])
    assert t.confidence < CHECK and any("shortened in Amount" in n for n in t.notes)
    rows = [[f"Person {i}", "Pune", i * 1.5] for i in range(1, 9)]
    t, got, _ = read(tmp_path / "a.xlsx", model, [["Sales (Rs in lakhs)", None, None], ["Name", "City", "Amount"], *rows])
    assert t.confidence < CHECK and any("in lakhs" in n for n in t.notes) and got[0][2] == 1.5

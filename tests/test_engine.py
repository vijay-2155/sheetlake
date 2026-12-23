import json
import random
from datetime import datetime

import duckdb
import openpyxl
import pytest

from sheetlake.columns import infer, number, phone, spread_columns
from sheetlake.engine import run
from sheetlake.relate import ALIASES, name_similarity
from sheetlake.rows import blank, fake_sheet, train
from sheetlake.tables import CHECK, find_tables, rule_header


@pytest.fixture(scope="session")
def model():
    return train()


def save(path, sheets):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        for r in rows:
            ws.append(r)
    wb.save(path)


def test_values():
    assert number("1,50,000") == 150000 and number("₹ 1,50,000.50") == 150000.5 and number("Rs. 500/-") == 500
    assert number("(250)") == -250 and number("00123") is None and number("12 & 13") is None
    assert phone(9876543210.0) == "9876543210" and phone("+91 98765 43210") == "9876543210" and phone(12345) is None


def test_misfits_are_kept_and_unclear_dates_flagged():
    c = infer(["14.11.2025", "24..08.2026", "01.02.2026", "02.02.2026", "03.02.2026", "ask Accounts", None])
    assert c["type"] == "date" and c["misfits"] == [(5, "ask Accounts")] and str(c["values"][0]) == "2025-11-14"
    assert "unclear" in infer(["01.02.2026", "03.04.2026"])["note"]


def test_common_word_does_not_match_names():
    sim, _ = name_similarity(["Staff Name", "Customer Name", "Mobile No", "Contact No", "Plot No", "Plot number"], ALIASES)
    assert sim[0, 1] < 0.6 and sim[2, 3] == 1 and sim[4, 5] == 1


def test_model_beats_rules_on_new_generated_sheets(model):
    rng, right, rules, lost = random.Random(999), 0, 0, 0
    for _ in range(150):
        rows, labels = fake_sheet(rng)
        rows = [[None if blank(v) else v for v in r] for r in rows]
        want = labels.index("header") if "header" in labels else None
        tables, skipped = find_tables(rows, [], model)
        right += (tables[0].header_row if tables else None) == want
        used = [i for i, r in enumerate(rows) if any(v is not None for v in r)]
        rule = rule_header([rows[i] for i in used])
        rules += (None if rule is None else used[rule]) == want
        seen = {(r, c) for t in tables for r in [*t.rows, t.header_row] for c in t.columns} | {(r, c) for r, cols, _ in skipped for c in cols}
        lost += sum(v is not None and (i, c) not in seen for i, r in enumerate(rows) for c, v in enumerate(r))
    print(f"model {right}/150 rules {rules}/150")
    assert lost == 0 and right > rules and right >= 135


def test_shifted_block_side_by_side_and_stacked(model):
    rng = random.Random(1)
    row = lambda i: [i, f"{i % 28 + 1:02}.05.2025", f"Person {i}", rng.randint(6 * 10**9, 10**10 - 1), i * 3, "Personal"]
    head = ["S No", "Date", "Owner", "Contact No", "Plot no", "Referral"]
    grid = [head] + [row(i) for i in range(1, 21)] + [[None] * 6] + [[*row(i)[1:], None] for i in range(21, 41)]
    tables, _ = find_tables(grid, [], model)
    assert [len(t.rows) for t in tables] == [20, 20]
    assert tables[1].header_row is None and tables[1].notes and tables[1].names == head[1:]

    left, right = [["Item", "Qty"]] + [[f"i{n}", n] for n in range(12)], [["City", "People"]] + [[f"c{n}", n * 9] for n in range(5)]
    grid = [l + [None] + (right[i] if i < len(right) else [None, None]) for i, l in enumerate(left)]
    grid += [[None] * 5, ["Vendor", "Bill Date", "Amount", None, None]] + [[f"v{n}", datetime(2025, 1, n + 1), n * 100, None, None] for n in range(8)]
    tables, _ = find_tables([r[:2] + [None] * 3 for r in grid[:13]] + grid[13:], [], model)
    assert [t.names for t in tables] == [["Item", "Qty"], ["Vendor", "Bill Date", "Amount"]]
    tables, _ = find_tables(grid[:13], [], model)
    assert sorted(t.names for t in tables) == [["City", "People"], ["Item", "Qty"]]


def test_whole_run(tmp_path, model):
    src, out, rng = tmp_path / "in", tmp_path / "out", random.Random(3)
    src.mkdir()
    plots = [f"P-{n}" for n in range(1, 41)]
    book = [["Booking register"], [], ["S No", "Plot No", "Mobile No", "Price"]] + [[i, p, 9000000000 + i, "1,50,000"] for i, p in enumerate(plots, 1)] + [["Total", None, None, 6000000]]
    paid = [["Receipt", "Plot number", "Contact No", "Amount", "Cash", "HDFC", "ICICI"]]
    for i in range(60):
        split = [rng.randint(0, 5) * 1000, rng.randint(1, 5) * 1000, rng.randint(0, 5) * 500]
        n = rng.randrange(40)
        paid.append([f"R{i}", plots[n], 9000000001 + n, sum(split), *split])
    save(src / "a.xlsx", {"Bookings": book, "Receipts": paid})
    save(src / "a copy.xlsx", {"Bookings": book[:-3]})
    (src / "broken.xlsx").write_bytes(b"not a workbook")
    r = run(src, out, model=model)
    assert [e["file"] for e in r["errors"]] == ["broken.xlsx"]
    con = duckdb.connect(str(out / "data.duckdb"), read_only=True)
    assert con.execute("SELECT count(*), sum(price), min(_row) FROM a__bookings").fetchone() == (40, 6000000, 4)
    assert con.execute("SELECT count(*) FROM _skipped WHERE reason = 'total row'").fetchone()[0] == 1
    assert con.execute("SELECT (SELECT sum(amount) FROM a__receipts__long) = (SELECT sum(amount) FROM a__receipts)").fetchone()[0]
    assert ("a__receipts", "plot_number") in [x["child"] for x in r["links"] if x["parent"] == ("a__bookings", "plot_no")]
    assert any(f["field"] == "phone" and ("a__receipts", "contact_no") in f["columns"] for f in r["fields"])
    assert any(c["overlap"] >= 0.5 for c in r["copies"])
    assert json.loads((out / "report.json").read_text())["files"] == 3


def test_unformatted_dates_and_total_column(model):
    months = [datetime(2026, m, 1) for m in range(1, 8)] + [46235.0, 46266.0]
    grid = [["Report"] + [None] * 9, ["Particulars", *months], ["Rent"] + [100.0] * 9, ["Food"] + [5.0] * 9, ["Fuel"] + [7.0] * 9, ["Tea"] + [1.0] * 9]
    tables, _ = find_tables(grid, [], model)
    assert tables[0].header_row == 1 and tables[0].names[-2:] == ["2026-08-01", "2026-09-01"]
    assert str(infer([datetime(2026, 7, 1), datetime(2026, 6, 1), 46235.0])["values"][2]) == "2026-08-01"

    # 'Cancelled' is rarely filled, so it must not be taken as the total even though it adds up where it is filled
    amounts = [[i * 10, i * 20, i * 30] for i in range(1, 31)]
    amounts[4][0] += 1000  # row 4 will not add up
    totals = [a[0] + a[1] + a[2] for a in amounts]
    totals[4] -= 1000
    cancelled = [2 * t if i < 6 and i != 4 else None for i, t in enumerate(totals)]
    cols = [infer(cancelled), infer(totals), *(infer(list(c)) for c in zip(*amounts))]
    where, _, total, _, wrong = spread_columns(["Cancelled", "Amount", "Cash", "HDFC", "ICICI"], cols)
    assert (where, total, wrong) == ([2, 3, 4], 1, [4])


def test_link_to_one_list_split_over_two_sheets(tmp_path, model):
    src, rng = tmp_path / "in", random.Random(5)
    src.mkdir()
    head = ["Plot No", "Owner", "Yards", "Mode"]
    owner = lambda i: [f"P-{i}", f"Owner {i}", 100 + i * 3, rng.choice(["Cash", "Loan"])]
    save(src / "b.xlsx", {"Booked": [head] + [owner(i) for i in range(1, 21)], "Registered": [head] + [owner(i) for i in range(21, 41)],
                          "Paid": [["Receipt No", "Plot number", "Paid"]] + [[f"R-{i}", f"P-{i % 40 + 1}", rng.randint(1, 99) * 100] for i in range(80)]})
    links = run(src, tmp_path / "out", model=model)["links"]
    assert any(x["child"] == ("b__paid", "plot_number") and x["parent"] == ("b__booked + b__registered", "plot_no") and x["inside"] == 1 for x in links)


def test_total_rows_are_found_by_their_sums(model):
    head = ["Date", "Details", "Mode", "Amount"]
    body = [[datetime(2025, 1, i), f"thing {i}", "Cash", i * 7.5] for i in range(1, 21)]
    total = sum(r[3] for r in body)
    for last in (["Acme Total Expenses", None, None, total], [None, None, None, total]):
        tables, skipped = find_tables([head, *body, last], [], model)
        assert len(tables[0].rows) == 20 and "sum" in skipped[-1][2]
    tables, _ = find_tables([head, *body, ["Acme Total Expenses", None, None, 5.0]], [], model)
    assert len(tables[0].rows) == 21 and "check it" in tables[0].notes[0]
    small = [["Item", "Qty"], ["a", 1], ["b", 2], ["c", 3], ["d", 6]]  # 6 is data, not a total
    assert len(find_tables(small, [], model)[0][0].rows) == 4


def test_headings_the_model_used_to_miss(model):
    years = [["Fuel plan"], [], [None, 2001, 2002, 2003], *([f"Line {i}", i / 7, i / 9, i / 11] for i in range(1, 9))]
    (t,), _ = find_tables([r + [None] * (4 - len(r)) for r in years], [], model)
    assert t.header_row == 2 and len(t.rows) == 8


def test_units_under_the_heading_are_not_the_table(model):
    rows = [["Date", "Tank level", "Daily use", "Free space"], [None, "Above heel", "Consumption", "MMBtu"], [None, "(MMBtu)", "(MMBtu)", None], [None] * 4,
            *([datetime(2001, 7, i), i * 100.5, i * 3.25, i * 7.75] for i in range(1, 21))]
    (t,), skipped = find_tables(rows, [], model)
    assert t.header_row == 0 and len(t.rows) == 20 and t.names == ["Date", "Tank level", "Daily use", "Free space"]
    assert [(r, why) for r, _, why in skipped] == [(1, "extra heading line"), (2, "extra heading line")]


def test_doubtful_tables_are_marked_with_the_reason(model):
    chart = [["Trading", "Marketing", "Support"], *([f"Person {i}" if i % 3 == c else None for c in range(3)] for i in range(12))]
    nameless = [["Company", None, "Amount"], *([i, f"Firm {i}", i * 10.5] for i in range(1, 13))]
    for rows, why in ((chart, "form"), (nameless, "without a name")):
        (t,), _ = find_tables(rows, [], model)
        assert t.confidence < CHECK and any(why in n for n in t.notes)
    tables, skipped = find_tables([["Insert drawing here", "see John"]], [], model)
    assert not tables and skipped == [(0, [0, 1], "a single line, not a table")]  # set aside, not lost

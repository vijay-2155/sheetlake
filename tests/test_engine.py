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
from sheetlake.tables import CHECK, find_tables, read_workbook, rule_header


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


def test_lists_of_numbers_stay_text():
    from sheetlake.columns import infer, number
    plots = infer([10, 12, 33, 47, 51, 60, 62, 70, 71, 80, 90, 95, "60,61", "125,126", "69,71,72", "157,158,163,164,165,166"])
    assert plots["type"] == "text" and plots["values"][-1] == "157,158,163,164,165,166" and plots["values"][0] == "10"
    assert number("60,61") is None and number("1,50,000") == 150000 and number("₹ 42,500") == 42500 and number("1,234,567.5") == 1234567.5
    amounts = infer([100, 200, 300, 400, "1,50,000", "42,500", "1,50,00"])  # one typing mistake does not turn money into text
    assert amounts["type"] == "integer" and amounts["values"][4] == 150000 and amounts["misfits"] == [(6, "1,50,00")]


HEAD = ["Region", "Name", "Item", "Amount"]
BODY = [["North", "Asha", "Pen", 120], [None, "Ravi", "Ink", 455], [None, "Tara", "Cap", 41], ["South", "Meena", "Pen", 310], [None, "John", "Cap", 275], [None, "Uma", "Ink", 27]]


def read(path, model, rows, *merges):
    """Through a real file, because the merges come from there. Returns (first table, its grid, skipped)."""
    wb = openpyxl.Workbook()
    for r in rows:
        wb.active.append(r)
    for m in merges:
        wb.active.merge_cells(m)
    wb.save(path)
    _, grid, found = next(read_workbook(path))
    tables, skipped = find_tables(grid, found, model)
    return tables[0], [[grid[r][c] for c in tables[0].columns] for r in tables[0].rows], skipped


def test_merged_cells_hold_for_every_row(tmp_path, model):
    f = tmp_path / "a.xlsx"
    regions = ["North"] * 3 + ["South"] * 3
    t, rows, _ = read(f, model, [HEAD, *BODY], "A2:A4", "A5:A7")
    assert [r[0] for r in rows] == regions and t.confidence >= CHECK
    _, rows, _ = read(f, model, [HEAD, *[[r[0] or '"', *r[1:]] for r in BODY]])
    assert [r[0] for r in rows] == regions
    dates = [[datetime(2025, 1, 5) if r[0] else None, *r[1:]] for r in BODY]
    _, rows, _ = read(f, model, [["Date", *HEAD[1:]], *dates], "A2:A4", "A5:A7")
    assert [str(r[0]) for r in rows] == ["2025-01-05"] * 6
    # subtotals inside the merged group are still totals, and its empty rows are not records
    t, rows, skipped = read(f, model, [HEAD, *BODY[:3], [None, "Sub Total", None, 616], *BODY[3:], [None] * 4, [None, "Sub Total", None, 612]], "A2:A5", "A6:A10")
    assert [r[0] for r in rows] == regions and sum(r[3] for r in rows) == 1228 and [r for r, *_ in skipped] == [4, 9]


def test_merged_amounts_are_not_counted_twice(tmp_path, model):
    rows = [["Invoice", "Client", "Phone", "Paid"], *[[f"I-{i}", f"Person {i}", 9876543210 if i == 1 else None if i < 4 else 9876543210 + i, 900 if i == 1 else None if i < 4 else i * 10] for i in range(1, 9)]]
    t, got, _ = read(tmp_path / "a.xlsx", model, rows, "C2:C4", "D2:D4")
    assert sum(r[3] or 0 for r in got) == 900 + 300 and [r[2] for r in got[:3]] == [9876543210] * 3
    assert t.confidence < CHECK and any("Excel row 2" in n for n in t.notes)
    rows[1][3] = "₹ 900"  # typed as text, still money
    assert [r[3] for r in read(tmp_path / "a.xlsx", model, rows, "D2:D4")[1][:3]] == ["₹ 900", None, None]


def test_what_looks_merged_or_grouped_is_marked(tmp_path, model):
    f = tmp_path / "a.xlsx"
    t, rows, _ = read(f, model, [HEAD, *BODY])  # blanks without a merge may be missing data
    assert rows[1][0] is None and t.confidence < CHECK and any("first column is empty on 4 of 6" in n for n in t.notes)
    t, rows, skipped = read(f, model, [HEAD[1:], ["North", None, None], *[r[1:] for r in BODY[:3]], ["South", None, None], *[r[1:] for r in BODY[3:]]], "A2:C2", "A6:C6")
    assert len(rows) == 6 and [r for r, *_ in skipped] == [1, 5] and t.confidence < CHECK
    t, rows, skipped = read(f, model, [HEAD[1:], *[r[1:] for r in BODY], ["Source: sales office", None, None]], "A8:C8")
    assert len(rows) == 6 and [r for r, *_ in skipped] == [7] and not any("merged across" in n for n in t.notes)  # a note under the table groups nothing
    sideways = [["Name", "Asha", "Ravi", "Meena"], ["City", "Pune", "Goa", "Agra"], ["Phone", 9876543210, 9876543211, 9876543212], ["Amount", 120, 455, 310]]
    t, _, _ = read(f, model, sideways)
    assert t.confidence < CHECK and any("sideways" in n for n in t.notes)


def test_merged_headings_on_three_levels(tmp_path, model):
    rows = [["Name", 2024, None, None, None, 2025, None, None, None], [None, "Jan", None, "Feb", None, "Jan", None, "Feb", None], [None, *["Plan", "Done"] * 4]]
    rows += [[f"Person {i}", *(i * 100 + k for k in range(8))] for i in range(1, 9)]
    t, got, _ = read(tmp_path / "a.xlsx", model, rows, "A1:A3", "B1:E1", "F1:I1", "B2:C2", "D2:E2", "F2:G2", "H2:I2")
    assert t.names == ["Name", *(f"{y} {m} {k}" for y in (2024, 2025) for m in ("Jan", "Feb") for k in ("Plan", "Done"))] and len(got) == 8


def test_a_line_that_counts_the_columns_is_not_the_table(model):
    head, body = ["Country", "Mining", "Food", "Chemicals", "Metals"], [[f"Country {i}", i * 1.5, "(D)" if i % 3 else i * 7.5, "(D)", i * 11.5] for i in range(1, 31)]
    gaps = [r for i, row in enumerate(body) for r in ([row] if i % 6 else [[None] * 5, row])]
    tables, skipped = find_tables([head, [None, "(1)", "(2)", "(3)", "(4)"], *gaps], [], model)
    assert [(t.header_row, len(t.rows)) for t in tables] == [(0, 30)] and tables[0].names == head
    assert (1, "column numbers under the heading") in [(r, why) for r, _, why in skipped]
    # 1 2 3 4 can also be a record
    (t,), _ = find_tables([["Block", "Floor", "Flat", "Rooms"], [1, 2, 3, 4], *([i, i % 5, i * 2, 3] for i in range(2, 20))], [], model)
    assert len(t.rows) == 19


def test_tables_under_each_other(model):
    head, none = ["Age", "Employed", "Looking for work", "Retired"], [None] * 4
    part = lambda n: [[f"Group {i}", i * n, i * n + 5, i * 3] for i in range(1, 7)]
    title = lambda text: [text, None, None, None]
    tables, _ = find_tables([title("Born abroad"), head, *part(10), none, title("Born here"), none, head, *part(70)], [], model)
    assert [(t.header_row, len(t.rows)) for t in tables] == [(1, 6), (11, 6)]
    assert all(t.confidence < CHECK for t in tables) and any("Born here" in n for n in tables[1].notes)  # the records cannot tell the two apart

    for again in ([], [title("Born abroad")], [title("Born abroad (continued)")]):  # one long list, printed on two pages
        (t,), _ = find_tables([title("Born abroad"), head, *part(10), none, *again, head, *part(70)], [], model)
        assert len([r for r in t.rows if r > 8 + len(again)]) == 6

    other = ["Town", "Shops", "Schools", "Parks"]
    tables, _ = find_tables([title("People"), head, *part(10), none, title("Places"), title("in 2025"), other, *part(3)], [], model)
    assert [(t.names, len(t.rows)) for t in tables] == [(head, 6), (other, 6)]

    (t,), _ = find_tables([head, *part(10), none, title("Born here"), head], [], model)  # the last heading has no rows
    assert t.rows[:6] == [1, 2, 3, 4, 5, 6]

    # an empty line after every record: a record of words is not a heading
    spaced = [r for i in range(20) for r in ([f"17-{i:04}-50", f"Station {i % 7}", "Hunt" if i % 4 else 5095037 + i], [None] * 3)]
    (t,), _ = find_tables([["Station no", "Location", "Contract"], *spaced], [], model)
    assert len(t.rows) == 20


def test_a_warning_needs_a_reason():
    from sheetlake.tables import Table, _doubt

    def doubt(head, rows, at=None):
        grid = [head, *[[None] * len(head)] * ((at or 1) - 1), *rows]
        t = Table(0, 0.4, list(range(len(head))), [None if v is None else str(v) for v in head], [i for i in range(1, len(grid)) if any(v is not None for v in grid[i])])
        _doubt(grid, t)
        return t
    rows = [[f"Shop {i}", i * 2.5, "(D)" if i == 3 else i * 7] for i in range(1, 9)]
    assert doubt(["Shop", "Sales", "Visits"], rows).confidence >= CHECK  # the model was unsure, but words over numbers are a heading
    for head in (["Shop 0", 12, 40], ["Asha", "Sales", None], ["Asha", "-", "Visits"]):  # maybe a record, which the blueprint must not show
        assert doubt(head, rows).confidence < CHECK
    assert doubt(["Name", "Town", "Team"], [["Asha", "Pune", "Red"], ["Ravi", "Goa", "Blue"]]).confidence < CHECK  # words over words prove nothing
    assert doubt(["Shop", "Sales", "Visits"], [*rows, ["Town", "People", "Area"], *rows]).confidence < CHECK  # another table may begin inside
    labels = doubt([None, None, "Sales", "Visits"], [["North", *r] for r in rows])
    assert labels.confidence >= CHECK and not labels.notes  # what a row is about often stands under no name
    gap = doubt(["Shop", "Sales", "Visits"], rows[:4] + [[None] * 3] * 6 + rows[4:])
    assert gap.confidence < CHECK and "between Excel rows 5 and 12" in gap.notes[0]
    grid = [["Shop", "Sales", "Visits"], *rows[:4], *[["Total", 9.5, 9]] * 6, *rows[4:]]
    totals = Table(0, 0.9, [0, 1, 2], ["Shop", "Sales", "Visits"], [1, 2, 3, 4, 11, 12, 13, 14])
    _doubt(grid, totals)
    assert totals.confidence >= CHECK and not totals.notes  # rows set aside as totals are not a gap

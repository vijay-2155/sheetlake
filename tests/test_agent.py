"""Follows guide.md the way a coding agent would: blueprint, own schema, then the sync code printed in the guide itself."""
import json
import re
import socket
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

import sheetlake
from sheetlake.api import make_app
from sheetlake.rows import train
from test_lake import KEY, OLD, book, row

ONLY = "b" * 20


@pytest.fixture(scope="module")
def url(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(make_app(tmp_path_factory.mktemp("lake"), KEY, train(), ONLY), port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True


@pytest.fixture(scope="module")
def guide():
    text = Path(sheetlake.__file__).with_name("guide.md").read_text()
    space = {}
    exec(re.search(r"```python\n(.*?)```", text, re.S)[1], space)
    return space


def test_an_app_built_from_the_guide_stays_in_step(url, guide):
    import urllib.request
    call = guide["call"]
    visits = [[i, datetime(2025, 3, i % 28 + 1), 9000000000 + i % 25 + 1, f"visit note {i}"] for i in range(1, 41)]
    for name, data in (("a.xlsx", book([row(i) for i in range(1, 31)])), ("b.xlsx", book(visits, "Visits", ["S No", "Visit date", "Mobile No", "Note"]))):
        urllib.request.urlopen(urllib.request.Request(f"{url}/files?name={name}&modified={OLD.isoformat()}", data, {"Authorization": f"Bearer {KEY}"}))

    seen = call(f"{url}/blueprint?rows=20", ONLY)
    text = json.dumps(seen)
    assert "Person 7" not in text and "9000000007" not in text and "a.xlsx" not in text and "visit note" not in text
    assert [(x["dataset"], x["field"], x["to_dataset"], x["inside"]) for x in seen["links"]] == [("visits", "mobile_no", "payments", 1.0)]
    phones = {r["mobile_no"] for d in seen["datasets"] if d["name"] == "payments" for r in d["fake_rows"]}
    assert all(r["mobile_no"] in phones for d in seen["datasets"] if d["name"] == "visits" for r in d["fake_rows"])
    for path in ("/datasets", "/changes", "/files", "/conflicts", "/datasets/payments/records"):
        with pytest.raises(urllib.request.HTTPError) as e:
            call(url + path, ONLY)
        assert e.value.code == 401

    db = sqlite3.connect(":memory:")  # my own design: other names, only the fields I want
    db.executescript("CREATE TABLE client (lake_id TEXT PRIMARY KEY, full_name TEXT, phone TEXT, paid NUMERIC, hidden INT DEFAULT 0); CREATE TABLE at (last INT); INSERT INTO at VALUES (0);")
    mine = {"customer": "full_name", "mobile_no": "phone", "amount": "paid"}

    def apply(c):
        if c["dataset"] != "payments" or c["action"] == "erased":
            return
        i = c["lake_id"]
        if c["action"] == "erase":
            db.execute("DELETE FROM client WHERE lake_id = ?", [i])
        elif c["action"] in ("delete", "restore"):
            db.execute("UPDATE client SET hidden = ? WHERE lake_id = ?", [c["action"] == "delete", i])
        else:
            if c["action"] == "insert":
                db.execute("INSERT INTO client (lake_id) VALUES (?)", [i])
            for f, v in c["after"].items():
                if f in mine:
                    db.execute(f"UPDATE client SET {mine[f]} = ? WHERE lake_id = ?", [v, i])

    def save(last):
        db.execute("UPDATE at SET last = ?", [last])
        db.commit()

    def step():
        guide["sync"](url, KEY, db.execute("SELECT last FROM at").fetchone()[0], apply, save)
        lake = {r["lake_id"]: tuple(r["data"].get(f) for f in mine) for r in call(f"{url}/datasets/payments/records?limit=1000", KEY)["records"]}
        assert {r[0]: r[1:] for r in db.execute("SELECT lake_id, full_name, phone, paid FROM client WHERE NOT hidden")} == lake
        return list(lake)

    ids = step()
    new = str(uuid.uuid4())
    for _ in range(2):  # the network failed, so the app sends it again
        call(f"{url}/datasets/payments/records", KEY, "POST", {"lake_id": new, "data": {"customer": "New", "amount": 5}})
    call(f"{url}/records/{ids[0]}", KEY, "PATCH", {"data": {"amount": 77}, "version": 1})
    call(f"{url}/records/{ids[1]}", KEY, "DELETE")
    call(f"{url}/records/{ids[2]}/erase", KEY, "POST")
    assert len(step()) == 29
    call(f"{url}/records/{ids[1]}/restore", KEY, "POST")
    assert len(step()) == 30


def test_blueprint_key_must_differ(tmp_path):
    with pytest.raises(SystemExit):
        make_app(tmp_path, KEY, None, KEY)


def test_guide_is_open_and_names_real_endpoints(tmp_path):
    with TestClient(make_app(tmp_path, KEY, 1)) as web:
        text, paths = web.get("/guide").text + web.get("/task").text, web.get("/openapi.json").json()["paths"]
    for _, path in re.findall(r"`(GET|POST|PATCH|DELETE) (/[^`?\s]*)", text):
        assert re.sub(r"\{\w+\}", "{}", path) in {re.sub(r"\{\w+\}", "{}", p) for p in paths}, path


def test_people_used_as_column_names_stay_out_of_the_blueprint(tmp_path):
    head, people = ["Date", "Item", "Total"], ["Asha", "Ravi", "Meena"]
    rows = [[datetime(2025, 1, i), f"task {i}", i * 60, i * 10, i * 20, i * 30] for i in range(1, 21)]
    with TestClient(make_app(tmp_path, KEY, train(), ONLY)) as web:
        web.post("/files", params={"name": "a.xlsx"}, content=book(rows, "Payouts", head + people), headers={"Authorization": f"Bearer {KEY}"})
        seen = web.get("/blueprint", headers={"Authorization": f"Bearer {ONLY}"})
    assert seen.json()["datasets"][0]["hidden_columns"] == 3 and not any(p.lower() in seen.text.lower() for p in people)

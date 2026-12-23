"""Attack a real lake server: kill it mid-write, many writers at once, damaged files. Then prove nothing was lost.
Usage: chaos.py [seconds]   Uses made-up data in a temporary folder."""
import io
import json
import os
import random
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter

import openpyxl

SECONDS, KEY = int(sys.argv[1]) if len(sys.argv) > 1 else 40, "chaos-key-0123456789"
folder = tempfile.TemporaryDirectory(prefix="lake-chaos-")
with socket.socket() as s:
    s.bind(("127.0.0.1", 0))
    PORT = s.getsockname()[1]
URL = f"http://127.0.0.1:{PORT}"
log = open(os.path.join(folder.name, "server.log"), "w")
seen = Counter()


def start():
    p = subprocess.Popen([sys.executable, "-m", "uvicorn", "--factory", "sheetlake.api:make_app", "--port", str(PORT), "--log-level", "warning"],
                         env=os.environ | {"LAKE_KEY": KEY, "LAKE_FOLDER": os.path.join(folder.name, "lake")}, stdout=log, stderr=log)
    for _ in range(200):
        try:
            urllib.request.urlopen(URL + "/health", timeout=1)
            return p
        except OSError:
            assert p.poll() is None, "the lake did not start again: see " + log.name
            time.sleep(0.1)
    raise SystemExit("the lake did not start")


def call(method, path, body=None, raw=None):
    """Returns (status, answer). Status 0: no answer, so the write may or may not have happened."""
    ask = urllib.request.Request(URL + path, raw if raw is not None else json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Authorization": f"Bearer {KEY}", "X-Actor": "chaos", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(ask, timeout=60) as r:
            status, answer = r.status, json.loads(r.read() or "null")
    except urllib.error.HTTPError as e:
        status, answer = e.code, e.read().decode(errors="replace")
    except (OSError, ValueError, EOFError) as e:
        status, answer = 0, str(e)
    except Exception as e:  # http.client errors from a killed server
        status, answer = 0, repr(e)
    seen[f"{method} {status}"] += 1
    return status, answer


def book(n, rows, seed):
    r = random.Random(seed)
    wb = openpyxl.Workbook()
    wb.active.title = f"Ledger {'abcdefghijklmnopqrstuvwxyz'[n % 26] * 3}"
    wb.active.append([f"{n} code", "Customer", "Amount", "Mode", f"note {n}"])
    for i in range(rows):
        wb.active.append([f"C{n}-{i}", f"Person {i}", r.randint(1, 9999), r.choice(["Cash", "Bank"]), f"remark {i}"])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


bad = []
check = lambda ok, what: ok or bad.append(what)
server = start()
status, first = call("POST", "/files?name=base.xlsx&modified=2025-01-01T00:00:00", raw=book(0, 60, 0))
HOME = first["tables"][0]["dataset"]

# 1. Sixteen writers add to the same counters. Every accepted change must be in the final sum.
targets = [call("POST", f"/datasets/{HOME}/records", {"data": {"customer": f"counter {i}", "amount": 0}})[1]["lake_id"] for i in range(3)]
added, guard = Counter(), threading.Lock()


def adder(seed):
    r = random.Random(seed)
    for _ in range(25):
        i = r.choice(targets)
        while True:
            _, now = call("GET", f"/records/{i}")
            status, _ = call("PATCH", f"/records/{i}", {"data": {"amount": now["data"]["amount"] + 1}, "version": now["version"]})
            if status == 200:
                with guard:
                    added[i] += 1
                break
            check(status == 409, f"counter answered {status}")


team = [threading.Thread(target=adder, args=(i,)) for i in range(16)]
[t.start() for t in team], [t.join() for t in team]
for i in targets:
    check(call("GET", f"/records/{i}")[1]["data"]["amount"] == added[i], "an accepted change was lost with many writers")
print(f"16 writers: {sum(added.values())} changes accepted, {seen['PATCH 409']} clashes refused and tried again")

# 2. Damaged and hostile files must be refused without harm.
good, r, codes = book(1, 30, 1), random.Random(5), Counter()
for n in range(80):
    data = bytearray(good)
    if n % 4 == 0:
        data = data[: r.randrange(len(data))]
    elif n % 4 == 1:
        for _ in range(20):
            data[r.randrange(len(data))] = r.randrange(256)
    elif n % 4 == 2:
        data = bytearray(r.randbytes(r.randrange(5000)))
    else:
        a = r.randrange(len(data))
        data[a:a + 200] = b""
    status, _ = call("POST", f"/files?name=damaged{n}.{r.choice(['xlsx', 'xls', 'xlsb'])}&modified=2025-01-01T00:00:00", raw=bytes(data))
    codes[status] += 1
    check(status in (200, 415, 422), f"damaged file answered {status}")
check(call("GET", "/health")[0] == 200, "the lake stopped after damaged files")
print(f"80 damaged files: {dict(codes)} (422 = refused with a reason, 200 = still readable)")

# 3. Kill the server without warning while files, adds, edits and deletes are running.
truth, unsure, files, stop, kills = {}, set(), {}, time.time() + SECONDS, 0


def writer(seed):
    r, mine = random.Random(seed), []
    while time.time() < stop:
        if not mine or r.random() < 0.4:
            i, values = str(uuid.uuid4()), {"customer": f"w{seed}", "amount": r.randint(1, 999)}
            while call("POST", f"/datasets/{HOME}/records", {"lake_id": i, "data": values})[0] == 0:
                time.sleep(0.2)  # same id again, as the guide says
            truth[i] = values
            mine.append(i)
        elif r.random() < 0.8:
            i, v = r.choice(mine), r.randint(1000, 9999)
            while call("PATCH", f"/records/{i}", {"data": {"amount": v}})[0] == 0:
                time.sleep(0.2)
            truth[i] = truth[i] | {"amount": v}
        else:
            i = mine.pop(r.randrange(len(mine)))
            while (status := call("DELETE", f"/records/{i}")[0]) == 0:
                time.sleep(0.2)
            check(status in (204, 410), f"delete answered {status}")
            truth[i] = None


def loader():
    n = 1
    while time.time() < stop:
        n += 1
        data = book(n, 1500, n)
        while (status := call("POST", f"/files?name=f{n}.xlsx&modified=2025-01-01T00:00:00", raw=data)[0]) == 0:
            time.sleep(0.2)
        check(status == 200, f"file answered {status}")
        files[f"f{n}.xlsx"] = 1500


team = [threading.Thread(target=writer, args=(i,)) for i in range(8)] + [threading.Thread(target=loader)]
[t.start() for t in team]
while time.time() < stop - 3:
    time.sleep(random.uniform(0.3, 2.5))
    server.send_signal(signal.SIGKILL)
    server.wait()
    kills += 1
    server = start()
[t.join() for t in team]
print(f"{kills} sudden kills while writing: {len(truth)} records added, {len(files)} files of 1,500 rows loaded")

# 4. The verdict: everything accepted is there, nothing is half there, and the history rebuilds the same data.
state, last = {}, 0
while (page := call("GET", f"/changes?since={last}&limit=5000")[1])["changes"]:
    check([c["seq"] for c in page["changes"]] == list(range(last + 1, page["last"] + 1)), "the change feed has a gap")
    for c in page["changes"]:
        row = state.setdefault(c["lake_id"], {"data": {}, "live": True})
        check(c["action"] != "insert" or not row["data"], "a record was inserted twice")
        row["data"] |= c["after"]
        row["live"] = c["action"] not in ("delete", "erase")
    last = page["last"]
lake = {}
for d in call("GET", "/datasets")[1]:
    at = 0
    while (page := call("GET", f"/datasets/{d['name']}/records?limit=1000&offset={at}")[1])["records"]:
        lake |= {x["lake_id"]: x["data"] for x in page["records"]}
        at += 1000
check(lake == {i: s["data"] for i, s in state.items() if s["live"]}, "history does not rebuild the current data")
for i, values in truth.items():
    check(lake.get(i) == values, "an accepted app change is missing or wrong")
loaded = {f["name"]: sum(t["new"] for t in f["summary"]) for f in call("GET", "/files")[1] if f["status"] == "loaded" and f["name"] in files}
check(loaded == files, "a file is missing or half loaded")
rows = Counter(v["code"].split("-")[0] if "code" in v else next((str(x).split("-")[0] for x in v.values() if str(x).startswith("C") and "-" in str(x)), "") for v in lake.values())
check(all(rows[f"C{n[1:-5]}"] == 1500 for n in files), "a file's rows are missing or doubled")
server.send_signal(signal.SIGTERM)
server.wait()
log.close()
errors = open(log.name).read().count("Traceback")
check(not errors, f"{errors} errors in the server log")
print(f"checked {len(lake):,} live records against {last:,} changes. Requests: {dict(sorted(seen.items()))}")
print("PASSED" if not bad else f"FAILED: {Counter(bad).most_common(8)}")
if errors:
    print(open(log.name).read()[-3000:])
raise SystemExit(bool(bad))

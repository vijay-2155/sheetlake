"""Load real files whose versions are known (the VEnron2 collection: one folder per file, versions numbered) and check the lake follows them.
Usage: versions.py FOLDER [groups] [groups per lake]"""
import json
import random
import sys
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

from sheetlake.lake import Lake, LakeError, same
from sheetlake.rows import train


def one(groups):
    n, shown, model = Counter(), [], train()
    with tempfile.TemporaryDirectory(prefix="lake-versions-") as tmp:
        lake, owners = Lake(tmp, model), defaultdict(set)
        jobs = [(v, g, f) for g in groups for v, f in enumerate(sorted(g.glob("*.xls*"), key=lambda p: int(p.name.split("_")[0])))]
        random.Random(1).shuffle(jobs)
        jobs.sort(key=lambda j: j[0])  # all first versions, then all second versions: like files arriving over time
        homes, t0 = defaultdict(set), time.time()
        for v, g, f in jobs:
            t = time.time()
            try:
                r = lake.add_file(f.name, f.read_bytes(), modified=datetime(2001, 1, 1) + timedelta(v))
            except LakeError as e:
                n["files refused"] += 1
                if "password" not in str(e).lower() and len(shown) < 6:
                    shown.append(f"refused {g.name}/{f.name}: {str(e)[-150:]}")
                continue
            n["files"] += 1
            if time.time() - t > 10:
                shown.append(f"slow {time.time() - t:.0f}s {g.name}/{f.name}")
            if r["already_loaded"]:
                n["identical files"] += 1
                continue
            here = Counter(t["sheet"] for t in r["tables"])
            for t in r["tables"]:
                n["tables"] += 1
                n["rows"] += t["rows"]
                n["records updated"] += t["changed"]
                n["to review"] += t["conflicts"]
                if here[t["sheet"]] == 1 and homes[g.name, t["sheet"]]:
                    n["tables seen before"] += 1
                    n["tables joined to their earlier version"] += t["dataset"] in homes[g.name, t["sheet"]]
                    if t["dataset"] not in homes[g.name, t["sheet"]] and random.random() < 0.15:
                        old = lake._dataset(next(iter(homes[g.name, t["sheet"]])))
                        new = lake._dataset(t["dataset"])
                        shown.append(f"NOT JOINED {g.name}/{f.name} [{t['sheet']}] rows {t['rows']} check={t['needs_check']}\n     old {list(old['fields'])[:9]}\n     new {list(new['fields'])[:9]}")
                owners[t["dataset"]].add(g.name)
            for t in r["tables"]:
                homes[g.name, t["sheet"]].add(t["dataset"])
            # The point of it all: every row of the file just loaded is one live record holding exactly what the sheet says.
            got = lake.rows("SELECT r.data, r.excel, r.deleted FROM sightings s JOIN records r USING (lake_id) WHERE s.file_id = ?", [r["file_id"]])
            ids = lake.rows("SELECT count(DISTINCT lake_id) AS d, count(*) AS n FROM sightings WHERE file_id = ?", [r["file_id"]])[0]
            n["rows missing or merged"] += max(0, sum(t["rows"] for t in r["tables"] if not t["repeats_a_tab"]) - ids["d"])
            n["tabs that repeat another tab"] += sum(t["repeats_a_tab"] for t in r["tables"])
            for x in got:
                data, excel = json.loads(x["data"]), json.loads(x["excel"])
                n["rows with a wrong value"] += x["deleted"] or any(not same(data.get(k), w) for k, w in excel.items())
        state = defaultdict(dict)
        for c in lake.rows("SELECT lake_id, after FROM changes ORDER BY seq"):
            state[c["lake_id"]] |= json.loads(c["after"])
        n["records that history cannot rebuild"] += sum(state[r["lake_id"]] != json.loads(r["data"]) for r in lake.rows("SELECT lake_id, data FROM records"))
        n["datasets"] += len(owners)
        mixed = {d: g for d, g in owners.items() if len(g) > 1}
        n["datasets shared by unrelated files"] += len(mixed)
        shown += [f"shared {d}: folders {sorted(g)[:4]}" for d, g in list(mixed.items())[:2]]
        lake.close()
    return n, shown


if __name__ == "__main__":
    groups = sorted({p.parent for p in Path(sys.argv[1]).rglob('*.xls*')})
    random.Random(3).shuffle(groups)
    groups, size, t0 = groups[: int(sys.argv[2]) if len(sys.argv) > 2 else None], int(sys.argv[3]) if len(sys.argv) > 3 else 10, time.time()
    total, shown = Counter(), []
    with ProcessPoolExecutor(8) as pool:
        for n, s in pool.map(one, [groups[i:i + size] for i in range(0, len(groups), size)]):
            total.update(n)
            shown += s
    print(f"{len(groups)} groups in {time.time() - t0:.0f}s")
    for k, v in total.items():
        print(f"  {k}: {v:,}")
    print("\n".join(shown[:25]))

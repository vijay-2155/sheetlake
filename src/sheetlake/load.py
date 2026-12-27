"""Send a folder of Excel files to a running lake, oldest first, so newer versions win."""
import argparse
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from .lake import TYPES, LakeError, saved_date


def main():
    p = argparse.ArgumentParser(prog="sheetlake-load", description=__doc__)
    p.add_argument("folder", type=Path)
    p.add_argument("--url", default="http://localhost:8080")
    p.add_argument("--actor", default="loader", help="who is adding the files; saved in the history")
    a = p.parse_args()
    key = os.environ.get("LAKE_KEY") or p.error("set LAKE_KEY to the lake's key")
    files, failed = [], 0
    for f in a.folder.rglob("*"):
        if f.suffix.lower() in TYPES and not f.name.startswith("~$"):
            try:
                files.append((saved_date(f.read_bytes(), f.name), f))
            except (LakeError, KeyError, OSError, ValueError) as e:
                print(f"SKIPPED {f}: {e}")
                failed += 1
    files = sorted((when or datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).replace(tzinfo=None), f) for when, f in files)
    for when, f in files:
        ask = urllib.request.Request(f"{a.url}/files?" + urllib.parse.urlencode({"name": f.name, "modified": when.isoformat()}), f.read_bytes(),
                                     {"Authorization": f"Bearer {key}", "X-Actor": a.actor, "Content-Type": "application/octet-stream"})
        try:
            with urllib.request.urlopen(ask) as r:
                done = json.load(r)
        except urllib.error.HTTPError as e:
            print(f"FAILED  {f.name}: {json.load(e).get('detail')}" if e.headers.get_content_type() == "application/json" else f"FAILED  {f.name}: {e}")
            failed += 1
            continue
        total = lambda k: sum(t[k] for t in done["tables"])
        print(f"{f.name}: already loaded" if done["already_loaded"] else f"{f.name}: {total('new')} new, {total('changed')} changed, {total('already_known')} already known, {total('conflicts')} to review")
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{a.url}/issues", headers={"Authorization": f"Bearer {key}"})) as r:
            found = json.load(r)
        if waiting := found["counts"].get("open"):
            print(f"\n{waiting} questions are open. See GET /issues.")
        for x in found["issues"]:
            if x["kind"] in ("tabs", "role"):
                print(f"- {x['file']}: {x['problem']}")
    except (OSError, ValueError) as e:  # the files are loaded, only the list of questions is not shown
        print(f"\nThe questions could not be read: {e}")
    raise SystemExit(1 if failed else 0)

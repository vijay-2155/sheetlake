import argparse
import json
from pathlib import Path

from .engine import run


def main():
    p = argparse.ArgumentParser(prog="sheetlake", description="Find tables, types, matching columns and links in a folder of Excel files.")
    p.add_argument("folder", type=Path)
    p.add_argument("-o", "--out", type=Path, default=Path("out"), help="replaces data.duckdb, report.json and report.md in this folder")
    p.add_argument("--aliases", type=Path, help='JSON like {"phone": ["whatsapp no"]}')
    a = p.parse_args()
    r = run(a.folder, a.out, json.loads(a.aliases.read_text()) if a.aliases else None)
    print(f"{len(r['tables'])} tables from {r['files']} files, {len(r['errors'])} files could not be read. Report: {a.out / 'report.md'}")
    raise SystemExit(1 if r["errors"] else 0)

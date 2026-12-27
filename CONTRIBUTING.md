# Contributing

Thank you for helping. The most useful thing you can send is a sheet layout that SheetLake reads wrongly.

**Never send real company data**, in an issue, a test or a pull request. Rebuild the layout in a small file with invented names and numbers.

## Set up

```bash
git clone https://github.com/vijay-2155/sheetlake
cd sheetlake
uv sync
uv run pytest
```

## Change something

1. For a larger change, open an issue first so we can agree on it.
2. Add a test that fails without your change. Build its sheet in code, as `tests/test_engine.py` does.
3. Keep the change small, and run `uv run pytest`.
4. If you changed how tables are read or stored, run the longer checks too:

```bash
uv run python eval/corpus.py FOLDER 900        # any folder of Excel files: no crash, no lost or changed cell
uv run python eval/versions.py FOLDER 100 4    # VEnron2: are known versions of real files followed?
uv run python eval/chaos.py 40                 # kills a real server mid-write, with many writers and damaged files
uv run python eval/understand.py FOLDER         # StatSheets: are tables and headings found where people marked them?
uv run python eval/check.py FOLDER LABELS.json # heading rows against your own answers: {"file.xlsx|Sheet": 5}
```

## Where things are

| File in `src/sheetlake/` | Job |
|---|---|
| `rows.py`, `tables.py` | Find headings and tables in a sheet |
| `columns.py`, `relate.py` | Types, matching columns and links |
| `lake.py` | Storage, versions, history and conflicts |
| `tabs.py` | What each tab is for, and which belong together |
| `review.py` | Problems, fixes and questions |
| `blueprint.py` | The description without real records |
| `api.py`, `load.py`, `cli.py` | Web API, folder loader and one-time report |
| `task.md`, `guide.md` | What AI agents and app developers read |

Two rules matter more than any feature: no cell disappears without a reason, and no value changes without a record of it.

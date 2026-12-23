# SheetLake

A box that holds one company's Excel files, the clean data inside them and every change made since.
Any app, in any language, plugs in over a web API. It runs offline: no AI service, no cloud account.

## Run the box

    export LAKE_KEY=$(openssl rand -hex 24)              # full access: for the app's server
    export LAKE_BLUEPRINT_KEY=$(openssl rand -hex 24)    # blueprint only: for whoever builds the app
    export LAKE_AGENT_KEY=$(openssl rand -hex 24)        # checking only: for the AI agent that fixes reading errors
    export LAKE_ALERT_URL=                               # optional: a Slack or Teams address for its questions
    docker build -t sheetlake .
    docker run -d --name acme-lake -p 127.0.0.1:8080:8080 -e LAKE_KEY -e LAKE_BLUEPRINT_KEY -e LAKE_AGENT_KEY -e LAKE_ALERT_URL -v acme-lake:/lake sheetlake

Then send it a folder of Excel files (also needs LAKE_KEY set), oldest version first:

    uv run sheetlake-load ~/old-excels --url http://localhost:8080 --actor asha

- Run **one box per company**, each with its own key and volume.
- The box speaks plain HTTP. Put HTTPS (Caddy, nginx, a cloud load balancer) in front before opening it to a network.
- The key gives full access, so call the lake from your app's server, never from a web page or phone app.
- Everything lives in the `/lake` volume. To back up, stop the box and copy the volume.

## Let an AI agent check it

After loading files, give any coding agent the agent key and this message:

> Read <url>/task and do it. The key is in LAKE_AGENT_KEY.

It fixes the reading errors that are clear, and flags the rest as questions for you: `GET /issues?status=flagged`, and `LAKE_ALERT_URL` if set.
Answer with the same `fix` or `close` calls and the full key, or tell the agent.

The agent key shows real records, because the agent must see the sheets. It cannot erase, delete, edit or download records,
and cannot choose between two amounts, dates or phone numbers.

## Build an app on it

**With a coding agent:** give it the blueprint key and this message.

> Build <your app>. Its data comes from the lake at <url>. Read <url>/guide first, then <url>/blueprint with the key in LAKE_BLUEPRINT_KEY.
> Design the database yourself, and list what the lake is missing.

**As a developer:** read the same `/guide` and `/blueprint`, and use `/docs` for the API.

With the blueprint key, neither sees a real record. The full key goes on the app's server when you deploy it.
Column headings do appear in the blueprint, so look through it once before you share it.

## Plug an app in

Send `Authorization: Bearer <key>`, and `X-Actor: <who>` on changes. Full interactive docs are at `/docs`.

| Need | Call |
|---|---|
| Add an Excel file | `POST /files?name=jan.xlsx` with the file as the body |
| What is in the lake | `GET /datasets?search=phone` |
| Read records | `GET /datasets/{name}/records?bank=HDFC&limit=100` |
| The data as it was | `GET /datasets/{name}/records?as_of=2026-01-31T00:00:00Z` |
| Add, change, delete | `POST /datasets/{name}/records`, `PATCH` or `DELETE /records/{lake_id}` |
| Undo a delete | `POST /records/{lake_id}/restore` |
| Who changed what | `GET /records/{lake_id}/history` |
| Keep an app in step | `GET /changes?since=<last number you handled>` |
| Settle disagreements | `GET /conflicts`, `POST /conflicts/{id}` with `{"keep": "app"}` or `"excel"` |
| Erase a person for good | `POST /records/{lake_id}/erase?delete_files=true` |

Send the `version` you read with a `PATCH`, and the lake refuses it (409) if someone else changed the record first.

## The rules it follows

- Originals are kept untouched and the same file is never loaded twice.
- A newer version of a sheet updates the records it already knows. An older one never changes a value.
- An edit made in an app stays. If a newer Excel changes that same value, it goes to `/conflicts` for a person.
- A row missing from the newest version of a sheet stays, and is listed in `/conflicts` with field `_row`. So is an undated row that repeats one from a different sheet. `"app"` keeps the row, `"excel"` deletes it.
- A deleted record does not come back when its Excel is loaded again.
- Times are in UTC. Which file is newer comes from the date saved inside the workbook.

## Without the box: one report from a folder

    uv sync
    uv run sheetlake FOLDER -o out
    uv run sheetlake FOLDER -o out --aliases my_names.json    # {"phone": ["whatsapp no"]}

`out/report.md` is for people, `out/report.json` for programs, `out/data.duckdb` holds the data. A new run replaces these three files.
The report and database contain your data, so do not commit `out/`.

## How it finds tables

| Job | Method |
|---|---|
| Header row | Random forest (scikit-learn) trained on generated messy sheets; rising dates across a row are a fixed rule |
| Total rows | Checked by adding up the rows above |
| Shifted columns with no header | Column profiles aligned with Needleman-Wunsch; always marked for checking |
| Types | Share of the whole column that fits, with a Wilson lower bound as the confidence |
| Values used as columns | Columns that add up to a total column, or column names that are months |
| Same field, different names | TF-IDF on names, shared values, known aliases, then clustering |

## Checks

    uv run pytest
    uv run python eval/check.py FOLDER LABELS.json     # LABELS: {"file.xlsx|Sheet": heading row}
    uv run python eval/chaos.py 40                 # kills a real server mid-write, many writers, damaged files
    uv run python eval/corpus.py FOLDER            # any folder of Excel files: no crash, no lost or altered cell
    uv run python eval/versions.py FOLDER 120 6    # VEnron2: does the lake follow known versions of real files?

Public files used: [VEnron2](https://figshare.com/articles/dataset/VEnron2/4798042) (research use) and
[SpreadsheetBench](https://huggingface.co/datasets/KAKA22/SpreadsheetBench).

## Known limits

- Rolling date columns (each version drops and adds days) and forms laid out for printing are not followed well. Check them.
- Two tables stacked with no blank row between them are read as one.
- If a combined sheet is loaded before the separate sheets it was made from, they stay one dataset. `sheetlake-load` avoids most of this by loading oldest first.
- Small side tables with no header are matched by position, so check those marked `needs_check`.
- Erasing rewrites the whole database file, and cannot reach backups or apps that already copied the record.
- Amounts are stored as floating point, as Excel does. Use NUMERIC in an app database.
- One box is one process. It suits one company's data, not thousands of users writing at once.
- Whole files are read into memory, up to 100 MB each.

## Licence

[MIT](LICENSE)

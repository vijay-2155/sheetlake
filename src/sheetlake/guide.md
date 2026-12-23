# Building an app on this lake

This is for whoever builds the app: a coding agent or a developer. The lake holds one company's records, cleaned out of
old Excel files. Design any database you like. The lake fills it, and stays in step with it both ways.

## 0. Check the data first

`GET /task` describes how an agent checks what the lake read from Excel, fixes what is clear and flags the rest.
Do it before you fill an app's database, because fixing a table gives its records new lake_ids.

## 1. Read the blueprint

`GET /blueprint` with `Authorization: Bearer <blueprint key>`. The blueprint key opens nothing else, so you never see real records.

- `datasets[].fields`: name, type (text, integer, decimal, date, datetime, boolean, phone, email, or empty), `filled` (share of records that have a value), `distinct` (number of different values), `unique` (nearly every value is different).
- `links`: fields whose values appear in another dataset. `inside` is the share of values found there. Below 1, some records have no match, so do not enforce a foreign key on it.
- `fake_rows`: made-up records in the right shape. `GET /blueprint?rows=200` gives more, for tests and demos.
- `hidden_columns`: how many columns are left out because their names are really values, such as months, staff or accounts. Give them one long table (`lake_id`, `name`, `amount`) and add a row for each key in `after` that is not in `fields`.
- `needs_check: true`: the engine had to guess this table's columns, so their names are hidden too. Ask the owner before relying on it.

## 2. Design the schema

- Split, join, rename or skip anything. Dataset and field names come from old Excel headers, so give them proper names.
- Keep a `lake_id` column (UUID, unique) on each table that is filled from a dataset. It never changes.
- Allow NULL unless `filled` is 1, and add your own fields freely.
- Store money as NUMERIC, not as floating point.
- List for the owner: fields you need that the lake does not have, and datasets you left out.

## 3. Fill the app's database and keep it in step

The first fill and every later update are the same loop. Run it on the server every minute or so, with the full key.
Save `last` in the same transaction as the rows. Then a crash at any point is safe, because the same changes are simply read again.

```python
import json, urllib.request

def call(url, key, method="GET", body=None, actor="app"):
    ask = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Authorization": f"Bearer {key}", "X-Actor": actor, "Content-Type": "application/json"})
    with urllib.request.urlopen(ask, timeout=60) as r:
        return json.loads(r.read() or "null")

def sync(url, key, last, apply, save):
    """apply(change) writes one change to your tables. save(last) stores the position and commits both together."""
    while True:
        page = call(f"{url}/changes?since={last}&limit=1000", key)
        if not page["changes"]:
            return last
        for change in page["changes"]:
            apply(change)
        last = page["last"]
        save(last)
```

What `apply` does for each `action`:

| action | Do this |
|---|---|
| `insert` | Insert a row with this `lake_id` and the values in `after` |
| `update`, `resolve` | Set only the fields in `after`. The others did not change |
| `delete` | Hide the row. It can come back |
| `restore` | Show the row again |
| `erase` | Delete the row for good, and any copies you made of it |
| `erased` | Ignore. It is an emptied old change of an erased record |

Ignore datasets and fields that you do not use. New fields can appear later.

## 4. Save what users do

Write to the lake first, then to your own database (or let the next sync bring it in). The lake is the master copy.

- Add: make a UUID in your app and send `POST /datasets/{name}/records` with `{"lake_id": "<uuid>", "data": {...}}`. If the network fails, send the same request again: it will not create a second record.
- Change: `PATCH /records/{lake_id}` with `{"data": {only the changed fields}, "version": <version you read>}`. A 409 means someone else changed it first: read it again and show the user.
- Delete: `DELETE /records/{lake_id}`. Undo: `POST /records/{lake_id}/restore`.
- Send `X-Actor: <user id>` each time, so the history shows who did it.
- Dates are `2026-12-31`, times are `2026-12-31T14:30:00`. A value of the wrong type is refused with 422 and a message you can show.

## Rules

- The full key stays on the server. Never put it in a web page, a phone app or a repository.
- Show open items from `GET /conflicts` to the owner. Do not settle them automatically.
- Every endpoint, with its inputs, is at `/docs` (for people) and `/openapi.json` (for programs).

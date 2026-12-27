"""Compare tables: same fields under different names, links between tables, and copies of the same table."""
import re
from collections import Counter, defaultdict

import numpy as np
from rapidfuzz import fuzz
from sklearn.cluster import AgglomerativeClustering
from sklearn.feature_extraction.text import TfidfVectorizer

from .rows import spaced

SAME_FIELD = 0.6
# Everyday names for the same thing. Add your own with --aliases.
ALIASES = {
    "phone": ["mobile", "mobile no", "contact no", "contact number", "phone no", "ph", "ph no", "cell", "telephone"],
    "customer_name": ["name of the owner", "customer", "client", "client name", "name of the customer", "buyer name"],
    "amount": ["amt", "amount rs", "amt rs"],
    "email": ["email id", "e mail", "mail id", "email address"],
    "serial_no": ["s no", "sl no", "sr no", "sno", "slno", "serial no"],
    "date_of_birth": ["dob", "birth date"],
}


def words(name):
    s = re.sub(r"([a-z])([A-Z])", r"\1 \2", name or "").lower()
    out = re.sub(r"[\s_]+", " ", spaced(s)).strip()
    out = re.sub(r"\b(number|num|nos)\b", "no", out)
    return re.sub(r" \d+$", "", out)  # contact_no_2 is still a contact no


def _overlap(a, b):
    return len(a & b) / min(len(a), len(b)) if min(len(a), len(b)) >= 3 else 0


def name_similarity(names, aliases):
    """Rare words count more than common ones, so 'Staff Name' and 'Customer Name' do not match on 'name'."""
    canonical = {words(a): k for k, group in aliases.items() for a in [k, *group]}
    clean = [words(n) for n in names]
    grams = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 4)).fit_transform([c or "?" for c in clean])
    tokens = TfidfVectorizer(token_pattern=r"\S+").fit_transform([c or "?" for c in clean])
    sim = np.asarray((0.5 * (grams @ grams.T) + 0.5 * (tokens @ tokens.T)).todense())
    for i, a in enumerate(clean):
        for j, b in enumerate(clean):
            ka, kb = canonical.get(a), canonical.get(b)
            if ka and kb:
                sim[i, j] = 1.0 if ka == kb else min(sim[i, j], 0.3)
            elif a and a == b:
                sim[i, j] = 1.0
            elif fuzz.ratio(a, b) >= 88:  # spelling slips
                sim[i, j] = max(sim[i, j], 0.9)
            else:  # an extra word usually changes the meaning: 'Name' is not 'Referral Name'
                ta, tb = set(a.split()), set(b.split())
                sim[i, j] *= 0.7 + 0.3 * len(ta & tb) / max(1, len(ta | tb))
    return sim, [canonical.get(c) for c in clean]


def match_fields(cols, aliases):
    """Group columns that mean the same thing. cols: dicts with table, name, type, keys (set of values)."""
    if len(cols) < 2:
        return []
    names, canonical = name_similarity([c["name"] for c in cols], aliases)
    numeric = {"integer", "decimal"}
    score = np.zeros_like(names)
    for i, a in enumerate(cols):
        for j in range(i + 1, len(cols)):
            b = cols[j]
            if a["table"] == b["table"]:
                continue
            same = a["type"] == b["type"] or {a["type"], b["type"]} <= numeric
            loose = "text" in (a["type"], b["type"])
            values = _overlap(a["keys"], b["keys"]) if a["type"] in ("text", "phone", "email") and same else 0
            s = names[i, j] * (1 if same else 0.8 if loose else 0.4)
            score[i, j] = score[j, i] = max(s, 0.55 * s + 0.45 * values, 0.75 * values if len(a["keys"] & b["keys"]) >= 5 else 0)
    distance = 1 - score
    for i, a in enumerate(cols):
        for j, b in enumerate(cols):
            if a["table"] == b["table"]:
                distance[i, j] = 0 if i == j else 2
    group = AgglomerativeClustering(None, metric="precomputed", linkage="average", distance_threshold=1 - SAME_FIELD).fit_predict(distance)
    members = defaultdict(list)
    for i, g in enumerate(group):
        members[g].append(i)
    out = []
    for idx in members.values():
        if len(idx) < 2:
            continue
        weakest = min(np.mean([score[i, j] for j in idx if j != i]) for i in idx)
        known = [canonical[i] for i in idx if canonical[i]]
        name = Counter(known).most_common(1)[0][0] if known else Counter(words(cols[i]["name"]).replace(" ", "_") for i in idx).most_common(1)[0][0]
        out.append(dict(field=name, confidence=float(weakest), columns=[(cols[i]["table"], cols[i]["name"]) for i in idx]))
    return sorted(out, key=lambda f: (-len(f["columns"]), -f["confidence"]))


def find_copies(tables, spread):
    """tables: {name: {column: list of text values}}. Same columns and same rows = a copy or a newer version.
    Columns that are really values (one per expense head) are left out: they change between versions of a sheet."""
    out, names = [], list(tables)
    for i, a in enumerate(names):
        for b in names[i + 1:]:
            ca, cb = (set(tables[t]) - spread[a] - spread[b] for t in (a, b))
            shared = sorted(ca & cb)
            if len(shared) < 3 or len(shared) / min(len(ca), len(cb)) < 0.7:
                continue
            ra, rb = (Counter(zip(*(tables[t][c] for c in shared))) for t in (a, b))
            small = min(ra.total(), rb.total())
            out.append(dict(a=a, b=b, shared_rows=(ra & rb).total(), overlap=(ra & rb).total() / small, rows_a=ra.total(), rows_b=rb.total()))
    return out


def find_links(con, cols, copies, aliases):
    """A link: nearly every value of one column exists in a near-unique column of another table."""
    same = {frozenset((c["a"], c["b"])) for c in copies if c["overlap"] >= 0.5}
    pool = [c for c in cols if c["linkable"] and not c["generated"] and len(c["keys"]) >= 5]
    # One list split over two sheets (Bookings + Registration) is also tried as a single parent.
    for c in copies:
        if frozenset((c["a"], c["b"])) not in same:
            for x in [p for p in pool if p["table"] == c["a"]]:
                for y in [p for p in pool if p["table"] == c["b"] and p["name"] == x["name"]]:
                    filled = len(x["keys"]) / x["unique"] + len(y["keys"]) / y["unique"]
                    pool.append(dict(x, table=f"{c['a']} + {c['b']}", parts=(c["a"], c["b"]), keys=x["keys"] | y["keys"], unique=len(x["keys"] | y["keys"]) / filled))
    if len(pool) < 2:
        return []
    names, _ = name_similarity([c["name"] for c in pool], aliases)
    con.execute("CREATE TEMP TABLE keys (col INTEGER, v VARCHAR)")
    import pyarrow as pa
    con.register("k", pa.table({"col": pa.array([i for i, c in enumerate(pool) for _ in c["keys"]], pa.int32()), "v": pa.array([v for c in pool for v in c["keys"]], pa.string())}))
    con.execute("INSERT INTO keys SELECT * FROM k")
    out = {}
    for child, parent, hits in con.execute("SELECT a.col, b.col, count(*) FROM keys a JOIN keys b USING (v) WHERE a.col <> b.col GROUP BY ALL").fetchall():
        a, b, alike = pool[child], pool[parent], names[child, parent]
        inside = hits / len(a["keys"])
        parents = b.get("parts", (b["table"],))
        if "parts" in a or any(p == a["table"] or frozenset((a["table"], p)) in same for p in parents) or b["unique"] < 0.9 or inside < 0.6:
            continue
        # Small whole numbers overlap by chance (1-100 is inside almost anything), so they also need a similar name.
        if "integer" in (a["type"], b["type"]) and alike < 0.5:
            continue
        score = inside * b["unique"] * (0.6 + 0.4 * float(alike))
        if score >= 0.5:
            back = out.get((parent, child))
            if back and back["confidence"] >= score:  # already listed the other way round
                continue
            out.pop((parent, child), None)
            out[child, parent] = dict(child=(a["table"], a["name"]), parent=(b["table"], b["name"]), inside=inside, parent_unique=b["unique"], confidence=score)
    con.execute("DROP TABLE keys")
    # keep a combined parent only when it finds clearly more than one sheet alone
    alone = {}
    for x in out.values():
        if " + " not in x["parent"][0]:
            alone[x["child"]] = max(alone.get(x["child"], 0), x["inside"])
    kept, combined = [], set()
    for x in sorted(out.values(), key=lambda x: (-x["confidence"], x["parent"])):
        if " + " in x["parent"][0]:
            if x["inside"] <= alone.get(x["child"], 0) + 0.1 or x["child"] in combined:
                continue
            combined.add(x["child"])
        kept.append(x)
    return kept

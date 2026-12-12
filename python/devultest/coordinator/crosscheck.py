"""Cross-checking a triage (4b step 2): when a second, blind pass is wanted (125), and how the two
results compare (124). Deterministic - no agent decides either."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3

from . import store

SKILL = "triage"
MAIN_BRANCH = "master"            # a failure here is checked whatever else it says
SAMPLE = 5                        # one in this many of the rest, by signature
FIXES = ("fix_code", "fix_test")  # results that could lead to a proposal in 4c
FIELDS = ("classification", "recommendation", "first_bad", "location")
_LINE = re.compile(r"(?::\d+(?:[-:]\d+)*|#L\d+(?:-L?\d+)?)$")


def wanted(db: sqlite3.Connection, item: sqlite3.Row, result: dict) -> str | None:
    """Why a first triage should be checked, or None. Decided once, as it arrives."""
    reasons = []
    if result.get("recommendation") in FIXES:
        reasons.append(f"it recommends {result['recommendation']}")
    if result.get("confidence") != "high":
        reasons.append(f"{result.get('confidence', 'no')} confidence")
    if db.execute("SELECT 1 FROM item_runs WHERE item_id = ? AND branch = ?",
                  (item["id"], MAIN_BRANCH)).fetchone():
        reasons.append(f"seen on {MAIN_BRANCH}")
    if not reasons and int(hashlib.sha256(item["signature"].encode()).hexdigest()[:8], 16) % SAMPLE == 0:
        reasons.append(f"sampled, one in {SAMPLE}")
    return ", ".join(reasons) or None


def compare(first: dict, check: dict) -> dict[str, dict]:
    """Field by field: each side's value and whether they agree. Summary and evidence are not
    compared - they are read side by side."""
    out = {}
    for field in FIELDS:
        a, b = first.get(field), check.get(field)
        if field == "first_bad":
            a, b = (a or {}).get("commit"), (b or {}).get("commit")
            same = _same_commit(a, b)
        elif field == "location":
            a, b = sorted({_file(x) for x in a or []}), sorted({_file(x) for x in b or []})
            same = (not a and not b) or bool(set(a) & set(b))
        else:
            same = a == b
        out[field] = {"first": a, "check": b, "agree": same}
    return out


def record(db: sqlite3.Connection, item_id: int, first_id: int, check_id: int) -> dict:
    """Compares a check with the first pass it checks and keeps the comparison."""
    rows = {r["id"]: json.loads(r["result"]) for r in db.execute(
        "SELECT id, result FROM results WHERE id IN (?, ?)", (first_id, check_id))}
    fields = compare(rows[first_id], rows[check_id])
    agreed = all(f["agree"] for f in fields.values())
    db.execute("""INSERT INTO comparisons (item_id, first_id, check_id, agreed, fields, created)
                  VALUES (?, ?, ?, ?, ?, ?)""",
               (item_id, first_id, check_id, int(agreed), json.dumps(fields), store.now()))
    return {"agreed": agreed, "fields": fields,
            "differ": [name for name, f in fields.items() if not f["agree"]]}


def latest(db: sqlite3.Connection, item_id: int) -> dict | None:
    row = db.execute("SELECT * FROM comparisons WHERE item_id = ? ORDER BY id DESC LIMIT 1",
                     (item_id,)).fetchone()
    if row is None:
        return None
    return {"first": row["first_id"], "check": row["check_id"], "agreed": bool(row["agreed"]),
            "fields": json.loads(row["fields"]), "created": row["created"]}


def score(result: dict, verdict: dict) -> dict[str, bool | None]:
    """A result against the developer's verdict (129): its classification, its recommendation,
    and its first bad commit when the verdict names one (None when it does not)."""
    return {"classification": result.get("classification") == verdict["classification"],
            "recommendation": result.get("recommendation") == verdict["recommendation"],
            "commit": None if not verdict.get("commit")
            else _same_commit((result.get("first_bad") or {}).get("commit"), verdict["commit"])}


def verdict(db: sqlite3.Connection, item_id: int) -> dict | None:
    """The item's latest verdict, and how every result on it scores against it."""
    row = db.execute("SELECT * FROM verdicts WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
    if row is None:
        return None
    given = {"classification": row["classification"], "recommendation": row["recommendation"],
             "commit": row["commit_sha"]}
    return {**given, "like": row["like_result"], "note": row["note"], "by": row["given_by"],
            "source": row["source"], "created": row["created"],
            "scores": {r["id"]: score(json.loads(r["result"]), given) for r in db.execute(
                "SELECT id, result FROM results WHERE item_id = ? ORDER BY id", (item_id,))}}


def _same_commit(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    a, b = a.lower(), b.lower()
    return min(len(a), len(b)) >= 7 and (a.startswith(b) or b.startswith(a))


def _file(location: str) -> str:
    """A location's file: a line or range after it dropped."""
    return _LINE.sub("", location.strip())
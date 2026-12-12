"""Verdicts (4b step 3, decision 129): the developer's answer to a work item, given once - the
classification, the recommendation, optionally the first bad commit, or "like result #n" - against
which every result on the item is scored. Never an agent's: the `verdict` scope is the developer's."""
from __future__ import annotations

import json
import sqlite3

from ..errors import Refused
from . import crosscheck, runs, skills, store, work
from .settings import Settings


def give(db: sqlite3.Connection, settings: Settings, item_id: int, actor: str, source: str, *,
         like: int | None = None, classification: str | None = None, recommendation: str | None = None,
         commit: str | None = None, note: str = "") -> dict:
    """Records a verdict; a later one replaces it, and the log keeps both. Changes no status."""
    item = work._get(db, item_id)
    if db.execute("SELECT 1 FROM results WHERE item_id = ?", (item_id,)).fetchone() is None:
        raise Refused(f"item #{item_id} has no result yet - there is nothing to judge")
    if like is not None:
        row = db.execute("SELECT result FROM results WHERE id = ? AND item_id = ?", (like, item_id)).fetchone()
        if row is None:
            raise Refused(f"result #{like} is not on item #{item_id}")
        body = json.loads(row["result"])
        classification = classification or body.get("classification")
        recommendation = recommendation or body.get("recommendation")
        commit = commit or (body.get("first_bad") or {}).get("commit")
    if not classification or not recommendation:
        raise Refused("a verdict names a classification and a recommendation - or a result it is like")
    schema = skills.load(settings, item["project"], crosscheck.SKILL)["result_schema"]["properties"]
    for field, value in (("classification", classification), ("recommendation", recommendation)):
        allowed = schema[field]["enum"]
        if value not in allowed:
            raise Refused(f"'{value}' is not a {field} - one of {', '.join(allowed)}")
    if commit and not runs.commit_exists(settings, item["project"], commit):
        raise Refused(f"no commit '{commit}' in {item['project']}'s repository")
    now = store.now()
    db.execute("""INSERT INTO verdicts (item_id, classification, recommendation, commit_sha, like_result, note,
                                        given_by, source, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
               (item_id, classification, recommendation, commit or None, like, note.strip() or None, actor,
                source, now))
    work._event(db, item_id, now, "verdict", actor,
                detail=f"{classification} / {recommendation}" + (f" at {commit[:7]}" if commit else "")
                + (f" (like #{like})" if like is not None else "") + (f": {note.strip()}" if note.strip() else ""))
    return {"item": item_id, **(crosscheck.verdict(db, item_id) or {})}
"""Notes: short, attributed remarks on a work item, a run or a key. Shared context - another
agent's view, to be checked against the runs before it is acted on (63)."""
from __future__ import annotations

import sqlite3

from dataclasses import dataclass
from ..errors import Refused
from . import store

MAX_TEXT = 4000


@dataclass(frozen=True)
class Blind:
    """What a check pass may not see (123): the item as its first pass found it. Notes made since
    that pass claimed it, and notes by any earlier agent on the item, wherever they are - on the
    item, a run or a key. Results, and the result lines of the item's log, are left out by work.show."""
    item: int
    since: str
    authors: frozenset[str]

    def hides(self, note: dict) -> bool:
        return note["created"] >= self.since or note["author"] in self.authors
    

def add(db: sqlite3.Connection, project: str, author: str, text: str, *, item: int | None = None,
        run_id: int | None = None, key: str | None = None) -> dict:
    """Exactly one target: an item's id, a run's row id, or a check or measurement key."""
    targets = [(kind, value) for kind, value in (("item", item), ("run", run_id), ("key", key))
               if value is not None]
    if len(targets) != 1:
        raise Refused("a note is on exactly one of: an item, a run, a key")
    text = text.strip()
    if not text:
        raise Refused("a note needs text")
    if len(text) > MAX_TEXT:
        raise Refused(f"a note is at most {MAX_TEXT} characters - this one is {len(text)}")
    kind, value = targets[0]
    if kind == "item" and db.execute("SELECT 1 FROM items WHERE id = ? AND project = ?",
                                     (item, project)).fetchone() is None:
        raise Refused(f"no item #{item} in {project}")
    if kind == "key" and db.execute(
            """SELECT 1 FROM checks c JOIN runs r ON r.id = c.run_id WHERE c.key = ? AND r.project = ?
               UNION SELECT 1 FROM measures m JOIN runs r ON r.id = m.run_id
               WHERE m.key = ? AND r.project = ? LIMIT 1""", (key, project, key, project)).fetchone() is None:
        raise Refused(f"no check or measurement called '{key}' in {project}")
    created = store.now()
    note_id = db.execute(
        "INSERT INTO notes (project, target_kind, target, author, text, created) VALUES (?, ?, ?, ?, ?, ?)",
        (project, kind, str(value), author, text, created)).lastrowid
    return {"note": note_id, "on": kind, "target": value, "author": author, "created": created}


def on(db: sqlite3.Connection, project: str, kind: str, target: object, blind: Blind | None = None) -> list[dict]:
    found = [dict(row) for row in db.execute(
        """SELECT id, author, text, created FROM notes WHERE project = ? AND target_kind = ? AND target = ?
           ORDER BY id""", (project, kind, str(target)))]
    return [n for n in found if blind is None or not blind.hides(n)]
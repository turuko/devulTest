"""Lessons (23, 68, 110): what an agent thinks belongs in the guide or a skill. Proposed here, filed
as a GitHub issue on the repository that half lives in - generic in devulTest, project in the
project's own - and accepted or rejected there by the user, who makes the edit. A lesson GitHub
cannot take now is kept and filed later."""
from __future__ import annotations

import functools
import re
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

from ..errors import Refused
from . import events, github, skills, store, scrub
from .settings import Settings

MAX_TEXT = 4000
PER_DAY = 5                 # lessons one proposer may make in 24 hours
MAX_ATTEMPTS = 20           # filing attempts before a lesson is left as failed
RETRY_EVERY = 300           # seconds between the filer's passes over pending lessons
LABEL = ("lesson", "5319e7", "A lesson an agent proposed for the agents' guide or skills")
_app: github.App | None = None


def propose(db: sqlite3.Connection, settings: Settings, project: str, author: str, text: str, target: str,
            half: str, skill: str | None, item: int | None, run_id: int | None, model: str | None,
            harness: str | None) -> int:
    if settings.github is None:
        raise Refused("this coordinator files lessons on GitHub, and has no [github] app configured")
    if target not in ("guide", "skill"):
        raise Refused("a lesson's target is 'guide' or 'skill'")
    if half not in ("generic", "project"):
        raise Refused("a lesson is for the 'generic' half (devulTest, any project) or the 'project' half")
    if target == "skill" and skill not in skills.names():
        raise Refused(f"no skill called '{skill}' - there are: {', '.join(skills.names())}")
    if target == "guide":
        skill = None
    if half == "project" and project not in settings.projects:
        raise Refused(f"this coordinator has no repository for '{project}' to file a project lesson on")
    text = text.strip()
    if len(text) < 20 or len(text) > MAX_TEXT:
        raise Refused(f"a lesson is 20 to {MAX_TEXT} characters - this one is {len(text)}")
    if item is not None and db.execute("SELECT 1 FROM items WHERE id = ? AND project = ?",
                                       (item, project)).fetchone() is None:
        raise Refused(f"no item #{item} in {project}")
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    made = db.execute("SELECT count(*) FROM lessons WHERE author = ? AND created >= ?", (author, since)).fetchone()[0]
    if made >= PER_DAY:
        raise Refused(f"{author} has proposed {made} lessons in the last 24 hours - the most one proposer may")
    return store.inserted(db.execute(
        """INSERT INTO lessons (project, target, half, skill, text, author, model, harness, item_id, run_id,
                                status, created, attempts)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 0)""",
        (project, target, half, skill, text, author, model, harness, item, run_id, store.now())))


def file(settings: Settings, lesson_id: int) -> dict:
    """Files one pending lesson as an issue. GitHub is called outside any database transaction."""
    with store.connect(settings.database) as db:
        row = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        run = db.execute("SELECT run FROM runs WHERE id = ?", (row["run_id"],)).fetchone() if row["run_id"] else None
    if row["status"] != "pending":
        return _answer(row)
    try:
        repo = _repo_for(settings, row)
        app = _get_app(settings)
        app.ensure_label(repo, *LABEL)
        issue = app.open_issue(repo, _title(row), _body(row, run["run"] if run else None), [LABEL[0]])
        update = ("filed", repo, issue["number"], issue["url"], None)
    except github.Leak as e:                     # its text carries a secret: never filed, never retried
        update = ("failed", None, None, None, str(e))    
    except github.GitHubError as e:
        attempts = row["attempts"] + 1
        update = ("pending" if attempts < MAX_ATTEMPTS else "failed", None, None, None, str(e))
    with store.connect(settings.database) as db:
        db.execute("""UPDATE lessons SET status = ?, repo = coalesce(?, repo), issue = coalesce(?, issue),
                      url = coalesce(?, url), last_error = ?, attempts = attempts + 1,
                      filed = CASE WHEN ? = 'filed' THEN ? ELSE filed END WHERE id = ?""",
                   (*update, update[0], store.now(), lesson_id))
        return _answer(db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone())


def file_pending(settings: Settings) -> int:
    with store.connect(settings.database) as db:
        ids = [row[0] for row in db.execute("SELECT id FROM lessons WHERE status = 'pending' ORDER BY id")]
    return sum(file(settings, i)["status"] == "filed" for i in ids)


def refresh(settings: Settings) -> int:
    """Reads each filed lesson's issue back: closed as completed is accepted, as not planned rejected."""
    with store.connect(settings.database) as db:
        rows = db.execute("SELECT * FROM lessons WHERE status IN ('filed', 'accepted', 'rejected')").fetchall()
    changed = 0
    for row in rows:
        state, reason = _get_app(settings).issue_state(row["repo"], row["issue"])
        status = ("accepted" if reason == "completed" else "rejected") if state == "closed" else "filed"
        if status != row["status"]:
            with store.connect(settings.database) as db:
                db.execute("UPDATE lessons SET status = ?, closed = ? WHERE id = ?",
                           (status, store.now() if state == "closed" else None, row["id"]))
            changed += 1
    return changed


def recent(db: sqlite3.Connection, everything: bool, limit: int = 50) -> list[sqlite3.Row]:
    where = "" if everything else "WHERE status IN ('pending', 'filed', 'failed')"
    return db.execute(f"SELECT * FROM lessons {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


class Filer(threading.Thread):
    """Files what GitHub could not take when it was proposed, every few minutes - and reads the
    lessons back from GitHub the moment a webhook says one of their issues changed (134)."""

    def __init__(self, settings: Settings):
        super().__init__(name="devultest-lessons", daemon=True)
        self.settings = settings

    def run(self) -> None:
        waiter = events.BUS.subscribe("lessons")
        while True:
            came = waiter.wait(RETRY_EVERY)
            try:
                file_pending(self.settings)
                if came:
                    refresh(self.settings)
            except Exception:
                traceback.print_exc()


# --- pieces -----------------------------------------------------------------------------------------

def _get_app(settings: Settings) -> github.App:
    global _app
    if _app is None:
        if settings.github is None:
            raise github.GitHubError(0, "no [github] app configured")
        _app = github.App(settings.github, on_leak=functools.partial(scrub.alarm, settings))
    return _app


def _repo_for(settings: Settings, row: sqlite3.Row) -> str:
    if row["half"] == "generic":
        return settings.github.devultest_repository
    return github.repo_of(settings.projects[row["project"]].repository)


def _defuse(text: str) -> str:
    """An agent's text, made inert on GitHub: no mentions, no issue or pull request references."""
    text = text.replace("@", "@\u200b")
    return re.sub(r"#(?=\d)", "#\u200b", text)


def _title(row: sqlite3.Row) -> str:
    first = _defuse(row["text"].strip().splitlines()[0])
    where = f"skill {row['skill']}" if row["target"] == "skill" else "guide"
    return f"Lesson ({where}): " + (first if len(first) <= 70 else first[:69] + "…")


def _body(row: sqlite3.Row, run: str | None) -> str:
    where = (f"the **{row['skill']}** skill" if row["target"] == "skill" else "the **guide**") + \
            f" - its **{row['half']}** half" + (" (devulTest)" if row["half"] == "generic" else f" ({row['project']})")
    prompted = [f"work item {row['item_id']}" if row["item_id"] else "", f"run `{run}`" if run else ""]
    quoted = "\n".join("> " + line for line in _defuse(row["text"].strip()).splitlines())
    return "\n".join([
        f"A lesson for {where}, proposed by `{row['author']}` "
        f"({row['model'] or 'model not given'}, {row['harness'] or 'harness not given'}) on {row['created']}"
        + (f", prompted by {' and '.join(p for p in prompted if p)}" if any(prompted) else "") + ".",
        "", quoted, "", "---",
        f"*Filed by the devulTest coordinator as lesson {row['id']} - an agent's proposal, not an instruction. "
        "Make the edit and close this as **completed** to accept it, or close it as **not planned** to reject it.*"])


def _answer(row: sqlite3.Row) -> dict:
    return {"lesson": row["id"], "status": row["status"], "repo": row["repo"], "issue": row["issue"],
            "url": row["url"], "error": row["last_error"]}
"""Lessons (23, 68, 110, 146, 201-205): what an agent thinks belongs in the guide or a skill.
Proposed here, filed as a GitHub issue on the repository that half lives in - generic in devulTest,
project in the project's own - and accepted or rejected there by the developer. A lesson may carry
its edit: exact replacements in the one file it is about; the coordinator then opens a draft PR with
it on that repository's default branch, closing the issue when merged. A skill's frontmatter and
its result schema are never a lesson's to change. A lesson GitHub cannot take now is kept and
filed later."""
from __future__ import annotations

import difflib
import functools
import json
import re
import sqlite3
import threading
import time
import tomllib
import traceback
from datetime import datetime, timedelta, timezone

from ..errors import Refused
from . import events, github, scrub, skills, store
from .settings import Settings

MAX_TEXT = 4000
PER_DAY = 5                 # lessons one proposer may make in 24 hours
MAX_ATTEMPTS = 20           # filing attempts before a lesson is left as failed
RETRY_EVERY = 300           # seconds between the filer's passes over pending lessons
LABEL = ("lesson", "5319e7", "A lesson an agent proposed for the agents' guide or skills")
GENERIC_ROOT = "python/devultest/agents"     # where devulTest keeps the generic half of the agents' files
MAX_EDITS = 5               # replacements in one lesson (201)
MAX_EDIT = 4000             # characters in one replacement's old or new text
MAX_FILE = 64 * 1024        # bytes of the file a lesson's edit leaves
PR_TRIES = 5                # attempts to build a lesson's PR GitHub keeps failing
_app: github.App | None = None


class Refusal(Exception):
    """A lesson's edit that cannot become a PR - said on its issue, not retried."""


def propose(db: sqlite3.Connection, settings: Settings, project: str, author: str, text: str, target: str,
            half: str, skill: str | None, item: int | None, run_id: int | None, model: str | None,
            harness: str | None, edits: list | None = None) -> int:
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
    edits = _checked(edits, target, half)
    if item is not None and db.execute("SELECT 1 FROM items WHERE id = ? AND project = ?",
                                       (item, project)).fetchone() is None:
        raise Refused(f"no item #{item} in {project}")
    since = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    made = db.execute("SELECT count(*) FROM lessons WHERE author = ? AND created >= ?", (author, since)).fetchone()[0]
    if made >= PER_DAY:
        raise Refused(f"{author} has proposed {made} lessons in the last 24 hours - the most one proposer may")
    return store.inserted(db.execute(
        """INSERT INTO lessons (project, target, half, skill, text, author, model, harness, item_id, run_id,
                                status, created, attempts, edits, pr_state)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, 0, ?, ?)""",
        (project, target, half, skill, text, author, model, harness, item, run_id, store.now(),
         json.dumps(edits) if edits else None, "pending" if edits else None)))


def file(settings: Settings, lesson_id: int) -> dict:
    """Files one pending lesson as an issue. GitHub is called outside any database transaction."""
    with store.connect(settings.database) as db:
        row = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        run = db.execute("SELECT run FROM runs WHERE id = ?", (row["run_id"],)).fetchone() if row["run_id"] else None
    if row["status"] != "pending" or not _claim(settings, lesson_id, "status", "pending", "filing"):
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
    if update[0] == "filed" and row["edits"]:
        return build_pr(settings, lesson_id)
    with store.connect(settings.database) as db:
        return _answer(db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone())


def file_pending(settings: Settings) -> int:
    """Files the lessons GitHub could not take, and builds the PRs it could not build."""
    with store.connect(settings.database) as db:
        ids = [row[0] for row in db.execute("SELECT id FROM lessons WHERE status = 'pending' ORDER BY id")]
        prs = [row[0] for row in db.execute(
            "SELECT id FROM lessons WHERE status = 'filed' AND pr_state = 'pending' ORDER BY id")]
    filed = sum(file(settings, i)["status"] == "filed" for i in ids)
    for i in prs:
        build_pr(settings, i)
    return filed


def build_pr(settings: Settings, lesson_id: int) -> dict:
    """A filed lesson's edit as a draft PR on its repository's default branch (202-204), said on its
    issue - or why there is none. GitHub is called outside any database transaction."""
    with store.connect(settings.database) as db:
        row = db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone()
        run = db.execute("SELECT run FROM runs WHERE id = ?", (row["run_id"],)).fetchone() if row["run_id"] else None
    if row["status"] != "filed" or row["pr_state"] != "pending" \
            or not _claim(settings, lesson_id, "pr_state", "pending", "building"):
        return _answer(row)
    built, reason = None, None
    try:
        built = _build(settings, row, run["run"] if run else None)
        state = "open"
    except (Refusal, github.Leak) as e:                     # never retried: the same edit would fail again
        state, reason = "refused", str(e)
    except github.GitHubError as e:
        state, reason = ("pending" if row["pr_attempts"] + 1 < PR_TRIES else "failed"), str(e)
    with store.connect(settings.database) as db:
        db.execute("""UPDATE lessons SET pr_state = ?, pr_reason = ?, pr_attempts = pr_attempts + 1,
                      pr_number = ?, pr_url = ?, pr_branch = ? WHERE id = ?""",
                   (state, reason, built and built["number"], built and built["url"], built and built["branch"],
                    lesson_id))
    said = (f"The edit this lesson carries is in draft PR {built['url']} - merging it closes this issue as "
            "completed." if built else
            f"No pull request for this lesson's edit: {_defuse(reason or '')}. The lesson stands as an issue - "
            "make the edit by hand and close this as completed, or close it as not planned."
            if state in ("refused", "failed") else None)
    if said:
        try:
            _get_app(settings).comment(row["repo"], row["issue"], said)
        except github.GitHubError:
            pass
    with store.connect(settings.database) as db:
        return _answer(db.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone())


def refresh(settings: Settings) -> int:
    """Reads each filed lesson's issue back: closed as completed is accepted, as not planned rejected -
    and each open lesson PR: merged, or closed unmerged (said on the issue, which stays open)."""
    with store.connect(settings.database) as db:
        open_prs = db.execute("SELECT * FROM lessons WHERE pr_state = 'open'").fetchall()
    changed = 0
    for row in open_prs:
        pr = _get_app(settings).pull(row["repo"], row["pr_number"])
        state = "merged" if pr.get("merged") else "closed" if pr.get("state") == "closed" else "open"
        if state != "open":
            with store.connect(settings.database) as db:
                db.execute("UPDATE lessons SET pr_state = ? WHERE id = ?", (state, row["id"]))
            if state == "closed":
                _get_app(settings).comment(row["repo"], row["issue"],
                                           f"{row['pr_url']} was closed without merging. The lesson stays open - "
                                           "make the edit by hand, or close this as not planned.")
            changed += 1
    with store.connect(settings.database) as db:
        rows = db.execute("SELECT * FROM lessons WHERE status IN ('filed', 'accepted', 'rejected')").fetchall()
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
        with store.connect(self.settings.database) as db:      # one coordinator: nothing is mid-way at its start
            db.execute("UPDATE lessons SET status = 'pending' WHERE status = 'filing'")
            db.execute("UPDATE lessons SET pr_state = 'pending' WHERE pr_state = 'building'")        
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


def _claim(settings: Settings, lesson_id: int, column: str, was: str, now: str) -> bool:
    """Takes a lesson's next step for this thread alone (206): the MCP call that proposed it and the
    filer, woken by the issue's own webhook, would otherwise both file it or both build its PR."""
    with store.connect(settings.database) as db:
        return db.execute(f"UPDATE lessons SET {column} = ? WHERE id = ? AND {column} = ?",
                          (now, lesson_id, was)).rowcount == 1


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


def _checked(edits: list | None, target: str, half: str) -> list[dict] | None:
    """A lesson's edits (201): 1 to MAX_EDITS exact replacements `{old, new}` in the one file the
    lesson is about - line endings made \\n; an empty `old` only alone, to create a project's
    project.md for a skill that has none."""
    if not edits:
        return None
    if not isinstance(edits, list) or len(edits) > MAX_EDITS:
        raise Refused(f"edits is a list of 1 to {MAX_EDITS} replacements")
    out = []
    for i, e in enumerate(edits, 1):
        if not isinstance(e, dict) or set(e) != {"old", "new"} or not all(isinstance(e[k], str) for k in e):
            raise Refused(f"edit {i}: an edit is {{\"old\": text, \"new\": text}} and nothing else")
        old, new = (e[k].replace("\r\n", "\n") for k in ("old", "new"))
        if len(old) > MAX_EDIT or len(new) > MAX_EDIT:
            raise Refused(f"edit {i}: old and new are at most {MAX_EDIT} characters each")
        if old == new:
            raise Refused(f"edit {i}: its new text is its old text")
        if not old and (len(edits) > 1 or half != "project" or target != "skill"):
            raise Refused(f"edit {i}: an empty old text creates a file - only alone, and only a project's "
                          "project.md for a skill (half project, target skill)")
        out.append({"old": old, "new": new})
    return out


def _relative(row: sqlite3.Row) -> str:
    """The one file a lesson is about, inside its half's agents folder (202)."""
    if row["target"] == "guide":
        return "guide.md"
    return f"skills/{row['skill']}/" + ("SKILL.md" if row["half"] == "generic" else "project.md")


def apply(text: str | None, edits: list[dict], path: str, at: str) -> str:
    """The file with the lesson's edits made in order, each old text found exactly once - or why not.
    A skill's frontmatter (its tools, whether it edits) must come out unchanged (202)."""
    if text is None:
        if len(edits) == 1 and not edits[0]["old"] and path.endswith("/project.md"):
            out = edits[0]["new"]
            return out if out.endswith("\n") else out + "\n"
        raise Refusal(f"{path} is not on the default branch at {at[:7]}")
    out = text
    for i, e in enumerate(edits, 1):
        if not e["old"]:
            raise Refusal(f"edit {i}: an empty old text creates a file, and {path} already exists")
        found = out.count(e["old"])
        if found != 1:
            raise Refusal(f"edit {i}: its old text is in {path} {found} times at {at[:7]} - it must be there exactly once")
        out = out.replace(e["old"], e["new"], 1)
    if out == text:
        raise Refusal("the edits leave the file as it was")
    if path.endswith("/SKILL.md"):
        front = lambda t: (m.group(0) if (m := skills.FRONT.match(t)) else None)
        if front(out) != front(text):
            raise Refusal("an edit changes the skill's frontmatter - its tools, or whether it edits - which a lesson "
                          "may not; only the procedure below it")
    if len(out.encode("utf-8")) > MAX_FILE:
        raise Refusal(f"the file would be over {MAX_FILE // 1024} KB")
    return out


def _build(settings: Settings, row: sqlite3.Row, run: str | None) -> dict:
    """The commit, branch and draft PR, through the App's one write path (144, 151, 172)."""
    app = _get_app(settings)
    repo = row["repo"]
    base = app.default_branch(repo)
    head = app.branch_head(repo, base)
    if head is None:
        raise Refusal(f"the default branch {base} is gone")
    if row["half"] == "generic":
        root = GENERIC_ROOT
    else:
        toml = app.file(repo, "devultest.toml", head)
        try:
            root = str(tomllib.loads(toml[1] if toml else "").get("agents", {}).get("path", "agents"))
        except tomllib.TOMLDecodeError:
            root = "agents"
    path = f"{root.strip('/')}/{_relative(row)}"
    found = app.file(repo, path, head)
    old = found[1] if found else None
    new = apply(old, json.loads(row["edits"]), path, head)
    tree = app.tree_with(repo, app.tree_of(repo, head), {path: new})
    first = _defuse(row["text"].strip().splitlines()[0])
    first = first if len(first) <= 60 else first[:59].rstrip() + "…"
    commit = app.commit_on(repo, f"Lesson {row['id']}: {first}\n\nProposed by {row['author']} "
                                 f"({row['model'] or 'model not given'}, {row['harness'] or 'harness not given'}); "
                                 f"committed by the devulTest coordinator's App.\n\nLesson: {row['id']} ({row['url']})",
                           tree, head)
    for n in range(1, 20):
        branch = f"devultest/lesson-{row['id']}" + (f"-{n}" if n > 1 else "")
        if app.create_branch(repo, branch, commit):
            break
    else:
        raise Refusal("no free branch name under devultest/lesson-…")
    pr = app.open_pull(repo, _title(row), branch, base, _pr_body(row, run, path, old or "", new, base))
    return {"number": pr["number"], "url": pr["url"], "branch": branch}


def _pr_body(row: sqlite3.Row, run: str | None, path: str, old: str, new: str, base: str) -> str:
    diff = "\n".join(l.rstrip("\n") for l in difflib.unified_diff(
        old.splitlines(True), new.splitlines(True), f"a/{path}", f"b/{path}"))
    fence = "`" * max(3, max((len(m) for m in re.findall(r"`+", diff)), default=0) + 1)
    when = ("**With the next devulTest release** - the coordinator reads the generic half from its installed "
            "package, so merging changes nothing until then (115)." if row["half"] == "generic" else
            f"**At once on merge** - the coordinator reads the project's half from `{base}` each time a lease starts.")
    prompted = [f"work item {row['item_id']}" if row["item_id"] else "", f"run `{run}`" if run else ""]
    quoted = "\n".join("> " + line for line in _defuse(row["text"].strip()).splitlines())
    return "\n".join([
        f"Lesson {row['id']}'s edit to `{path}`, proposed by `{row['author']}` "
        f"({row['model'] or 'model not given'}, {row['harness'] or 'harness not given'})"
        + (f", prompted by {' and '.join(p for p in prompted if p)}" if any(prompted) else "") + ". "
        "**An agent wrote it, and merging it changes what the next agents are told - read it as such.**",
        "", quoted, "", "### The edit", "", f"{fence}diff", diff, fence, "", f"**When it takes effect:** {when}",
        "", "---", f"*Built by the devulTest coordinator from lesson {row['id']}. Merge it to accept the lesson, or "
        "close it to decline - the issue then stays open, to edit by hand or close as not planned.*",
        "", f"Closes #{row['issue']}"])


def _answer(row: sqlite3.Row) -> dict:
    return {"lesson": row["id"], "status": row["status"], "repo": row["repo"], "issue": row["issue"],
            "url": row["url"], "error": row["last_error"], "pr": row["pr_state"],
            "pr_url": row["pr_url"], "pr_reason": row["pr_reason"]}
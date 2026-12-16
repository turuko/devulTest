"""Work items on GitHub (4b step 3b, decision 131): every item an issue in its project's repository,
kept current by the App - status, runs, results, the comparison, the verdict - and read back:
a ticked answer or `/verdict` is a verdict, `/check` asks for a check, closing the issue closes the
item. The coordinator is on the tailnet, so it polls; GitHub is never called inside a transaction."""
from __future__ import annotations

import functools
import hashlib
import json
import re
import shlex
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

from ..errors import Refused
from . import events, github, store, verdicts, work, scrub, fixes
from .settings import Settings

SWEEP = 600                                 # seconds between full passes, which mend what an event missed
LABEL = ("work-item", "0e8a16", "A work item the devulTest coordinator raised from CI")
STATUS_LABELS = {"open": "fbca04", "triaged": "1d76db", "checking": "5319e7", "agreed": "0e8a16",
                 "disputed": "d93f0b", "cleared": "c5def5", "closed": "cccccc"}
QUIET = ("claimed", "released", "expired", "created")    # events the issue does not comment on
PR_LABEL = ("pr-open", "5319e7", "A pull request for this work item is open")
OPTION = re.compile(r"^\s*[-*] \[([ xX])\] .*<!-- option:([^ ]+) -->\s*$", re.MULTILINE)
TASK = re.compile(r"^(\s*(?:>\s*)*(?:[-*+]\s+)+)\[([ xX])\]", re.MULTILINE)
_app: github.App | None = None
_labelled: set[str] = set()


def sync(settings: Settings, touched: set[tuple[str, int]] | None = None, sweep: bool = True) -> dict:
    """One pass: opens the issues items want, then brings each item and its issue level - what
    happened on GitHub first, then what happened here. A sweep also asks GitHub which issues changed
    since the last sweep; otherwise `touched` - the issues webhooks rang for - says it (134)."""
    if settings.github is None:
        return {"opened": 0, "synced": 0, "errors": []}
    app = _get_app(settings)
    started = datetime.now(timezone.utc)
    done = {"opened": 0, "synced": 0, "errors": []}
    for project, project_settings in settings.projects.items():
        repo = github.repo_of(project_settings.repository)
        try:
            _labels(app, repo)
            rang = {number for r, number in (touched or set()) if r == repo}
            since = _state(settings, f"issues_since:{repo}") if sweep else None
            changed = rang | ({i["number"] for i in app.issues_since(repo, LABEL[0], since)} if since else set())
        except github.GitHubError as e:
            done["errors"].append(f"{repo}: {e}")
            continue
        with store.connect(settings.database) as db:
            rows = db.execute(
                """SELECT i.id, i.issue_number,
                          (SELECT max(id) FROM item_events WHERE item_id = i.id) AS last_event, i.issue_event
                   FROM items i WHERE i.project = ? AND i.issue_wanted = 1 ORDER BY i.id""", (project,)).fetchall()
        for row in rows:
            fresh = row["issue_number"] is None
            if not (fresh or row["issue_number"] in changed or (row["last_event"] or 0) > row["issue_event"]):
                continue
            try:
                if fresh:
                    _open(settings, app, repo, row["id"])
                    done["opened"] += 1
                else:
                    _sync_item(settings, app, repo, row["id"])
                    done["synced"] += 1
            except (github.GitHubError, Refused) as e:
                done["errors"].append(f"item {row['id']}: {e}")
        if sweep and not done["errors"]:                  # a failed pass looks again from where it started
            _set_state(settings, f"issues_since:{repo}", (started - timedelta(seconds=5)).isoformat(timespec="seconds"))
    return done


class Syncer(threading.Thread):
    def __init__(self, settings: Settings):
        super().__init__(name="devultest-issues", daemon=True)
        self.settings = settings

    def run(self) -> None:
        waiter = events.BUS.subscribe("db", "github")
        touched: set[tuple[str, int]] = set()
        last_sweep = 0.0
        while True:
            sweep = time.monotonic() - last_sweep >= SWEEP
            try:
                for error in sync(self.settings, touched, sweep)["errors"]:
                    print(f"issues: {error}", flush=True)
                touched = set()
            except Exception:
                traceback.print_exc()
            if sweep:
                last_sweep = time.monotonic()
            came = waiter.wait(max(1.0, SWEEP - (time.monotonic() - last_sweep)))
            touched |= {payload for topic, payload in came if topic == "github" and isinstance(payload, tuple)}
            time.sleep(0.2)             # a burst of commits is one pass


# --- one item ---------------------------------------------------------------------------------------

def _open(settings: Settings, app: github.App, repo: str, item_id: int) -> None:
    with store.connect(settings.database) as db:
        view = _view(db, item_id)
        last = db.execute("SELECT coalesce(max(id), 0) FROM item_events WHERE item_id = ?", (item_id,)).fetchone()[0]
    body, ticks = _render(view)
    issue = app.open_issue(repo, _title(view), body, _labels_for(view))
    with store.connect(settings.database) as db:
        db.execute("""UPDATE items SET issue_repo = ?, issue_number = ?, issue_url = ?, issue_state = 'open',
                      issue_event = ?, issue_ticks = ?, issue_body = ? WHERE id = ?""",
                   (repo, issue["number"], issue["url"], last, json.dumps(sorted(ticks)), _hash(body), item_id))


def _sync_item(settings: Settings, app: github.App, repo: str, item_id: int) -> None:
    with store.connect(settings.database) as db:
        item = work._get(db, item_id)
    number = item["issue_number"]
    issue = app.issue(repo, number)
    comments = [c for c in app.comments(repo, number) if c["id"] > item["issue_comment"]]
    replies = []

    # what happened on GitHub: a tick, comments, the issue closed or reopened
    with store.connect(settings.database) as db:
        ticked = {key for mark, key in OPTION.findall(issue.get("body") or "") if mark.lower() == "x"}
        new = ticked - set(json.loads(item["issue_ticks"] or "[]"))     # what the developer ticked since
        if len(new) > 1:
            replies.append("More than one answer was ticked - tick the one that is right.")
        elif new and new != {"neither"}:
            replies.append(_verdict(db, settings, item_id, "github", *_option(next(iter(new)))))
        for c in comments:
            if (c.get("user") or {}).get("type") == "Bot":
                continue
            replies += _command(db, settings, item_id, c)
        if issue["state"] != item["issue_state"]:
            status = work._get(db, item_id)["status"]
            if issue["state"] == "closed" and status != "closed":
                work.close(db, item_id, "github", issue.get("state_reason") or "closed on GitHub")
            elif issue["state"] == "open" and status == "closed":
                work.reopen(db, item_id, "github")
        last_comment = max([item["issue_comment"]] + [c["id"] for c in comments])
        db.execute("UPDATE items SET issue_state = ?, issue_comment = ?, issue_ticks = ? WHERE id = ?",
                   (issue["state"], last_comment, json.dumps(sorted(ticked)), item_id))

    # what happened here: new events as one comment, the body, the labels, the state
    with store.connect(settings.database) as db:
        view = _view(db, item_id)
        events = db.execute("SELECT * FROM item_events WHERE item_id = ? AND id > ? ORDER BY id",
                            (item_id, item["issue_event"])).fetchall()
    said = [f"- **{e['kind']}**" + (f" by `{e['actor']}`" if e["actor"] not in ("coordinator",) else "")
            + (f": {github.defuse(e['detail'])}" if e["detail"] else "")
            for e in events if e["kind"] not in QUIET and not e["actor"].startswith("github")]
    text = "\n".join(([github.defuse(r) for r in replies] + ([""] if replies and said else []) + said))
    if text.strip():
        app.comment(repo, number, text)
    body, ticks = _render(view)
    wanted = _wanted_state(view)
    change = {}
    if _hash(body) != item["issue_body"] or (issue.get("body") or "") != body:
        change["body"] = body
    labels = _labels_for(view)
    if sorted(label["name"] for label in issue.get("labels", [])) != sorted(labels):
        change["labels"] = labels
    if wanted[0] != issue["state"]:
        change["state"] = wanted[0]
        if wanted[1]:
            change["state_reason"] = wanted[1]
    if change:
        app.update_issue(repo, number, **change)
    with store.connect(settings.database) as db:
        db.execute("""UPDATE items SET issue_event = ?, issue_ticks = ?, issue_body = ?, issue_state = ?
                      WHERE id = ?""",
                   (events[-1]["id"] if events else item["issue_event"], json.dumps(sorted(ticks)), _hash(body),
                    change.get("state", issue["state"]), item_id))


def _verdict(db: sqlite3.Connection, settings: Settings, item_id: int, by: str, classification: str,
             recommendation: str, commit: str | None) -> str:
    try:
        verdicts.give(db, settings, item_id, by, "github", classification=classification,
                      recommendation=recommendation, commit=commit)
        return f"Verdict recorded: {classification} / {recommendation}" + (f" at {commit[:7]}" if commit else "") + "."
    except Refused as e:
        return f"No verdict recorded: {e}"


def _command(db: sqlite3.Connection, settings: Settings, item_id: int, comment: dict) -> list[str]:
    """`/verdict <classification> <recommendation> [commit]
    [note…]`, `/check [reason]` or `/fix [profile]`, from a judge. Anything else, 
    or anyone else, is conversation."""
    login = ((comment.get("user") or {}).get("login") or "").lower()
    out = []
    for line in (comment.get("body") or "").splitlines():
        line = line.strip()
        if not line.startswith(("/verdict", "/check", "/fix")):
            continue
        if settings.github is None or login not in settings.github.judges:
            out.append(f"`{line.split()[0]}` counts only from a judge (`[github] judges`).")
            continue
        try:
            words = shlex.split(line)
        except ValueError:
            words = line.split()
        if words[0] == "/fix":
            try:
                out.append(f"Fix wanted: {fixes.want(db, settings, item_id, f'github:{login}', words[1] if len(words) > 1 else None)}.")
            except Refused as e:
                out.append(f"No fix: {e}")
        elif words[0] == "/check":
            try:
                out.append(f"Check wanted: {work.want_check(db, item_id, f'github:{login}', ' '.join(words[1:]))}.")
            except Refused as e:
                out.append(f"No check: {e}")
        elif words[0] == "/verdict":
            if len(words) < 3:
                out.append("Usage: `/verdict <classification> <recommendation> [commit]`.")
                continue
            commit = words[3] if len(words) > 3 and re.fullmatch(r"[0-9a-fA-F]{7,40}", words[3]) else None
            out.append(_verdict(db, settings, item_id, f"github:{login}", words[1], words[2], commit))
    return out


# --- what the issue shows ---------------------------------------------------------------------------

def _view(db: sqlite3.Connection, item_id: int) -> dict:
    view = work.show(db, item_id)
    view["others"] = [dict(r) for r in db.execute(
        """SELECT DISTINCT o.id, o.issue_number, o.suite FROM item_runs a JOIN runs r ON r.id = a.run_id
           JOIN runs r2 ON r2.commit_sha = r.commit_sha AND r2.project = r.project
           JOIN item_runs b ON b.run_id = r2.id JOIN items o ON o.id = b.item_id
           WHERE a.item_id = ? AND o.id != ? AND o.status IN ('open', 'triaged', 'checking', 'agreed', 'disputed')
           ORDER BY o.id""", (item_id, item_id))]
    return view


def _title(view: dict) -> str:
    keys = view["keys"]
    what = "; ".join(keys[:2]) + (f"; +{len(keys) - 2} more" if len(keys) > 2 else "")
    return f"{view['suite']}: {what}"[:240]


def _labels_for(view: dict) -> list[str]:
    return [LABEL[0], _status(view)] + ([PR_LABEL[0]] if any(p["state"] == "open" for p in view.get("prs", [])) else [])


def _status(view: dict) -> str:
    return view["status"] if view["status"] in STATUS_LABELS else "open"


def _wanted_state(view: dict) -> tuple[str, str | None]:
    if view["status"] == "closed":
        return "closed", "completed"
    if view["status"] == "cleared" and not view["results"]:
        return "closed", "not_planned"          # cleared before anyone triaged it: nothing to judge
    return "open", None


def _key(classification: str, recommendation: str, commit: str | None) -> str:
    return f"{classification}|{recommendation}|{(commit or '')[:7]}"


def _option(key: str) -> tuple[str, str, str | None]:
    classification, recommendation, commit = (key.split("|") + ["", ""])[:3]
    return classification, recommendation, commit or None


def _render(view: dict) -> tuple[str, set[str]]:
    """The issue's body, and the options it shows ticked - those the recorded verdict matches."""
    d = _safe
    out = [f"**{view['status']}** · suite `{view['suite']}` · {view['kind']} · coordinator item {view['id']}"
           + (f" · check wanted: {d(view['check'])}" if view.get("check") and view["status"] == "triaged" else ""), "",
           "**What moved**", *[f"- `{k}`" for k in view["keys"]], "", "**Runs**"]
    out += [f"- `{r['run']}` · {r['machine']} · {r['branch'] or '-'} · `{r['commit']}`"
            + (f" · [CI]({r['ci_url']})" if r.get("ci_url") else "") for r in view["runs"][-10:]]
    if len(view["runs"]) > 10:
        out.append(f"- … and {len(view['runs']) - 10} earlier")
    
    shown_prs = [p for p in view.get("prs", []) if p["url"]]
    if shown_prs:
        out += ["", "**Pull requests**"] + [f"- {p['url']} · {p['kind']} into `{p['base']}` · {p['state']}"
                                            + (" · pushed to by a person" if p["human"] else "") for p in shown_prs]
    
    if view["others"]:
        out += ["", "**Also raised on these commits:** " + ", ".join(
            (f"#{o['issue_number']}" if o["issue_number"] else f"item {o['id']}") + f" ({o['suite']})" for o in view["others"])]
    out += ["", "### Results"]
    if not view["results"]:
        out.append("_No triage yet._")
    for r in view["results"]:
        b = r["result_body"]
        first_bad = b.get("first_bad") or {}
        out += ["", f"**Result {r['result']}** · {r['pass']} pass · {r['model'] or 'model not given'} "
                    f"({r['harness'] or 'harness not given'}) · skill {r['skill_version']}",
                f"- **{b.get('classification')}**, {b.get('confidence')} confidence → **{b.get('recommendation')}**",
                f"- first bad: " + (f"`{first_bad.get('run')}` at `{(first_bad.get('commit') or '')[:7]}`" if first_bad else "not told")]
        if b.get("location"):
            out.append("- location: " + ", ".join(f"`{d(x)}`" for x in b["location"]))
        out += [""] + ["> " + line for line in d(b.get("summary") or "").splitlines()]
        if b.get("open_questions"):
            out += ["", "Open questions:"] + [f"- {d(q)}" for q in b["open_questions"]]
    c = view.get("comparison")
    if c:
        out += ["", f"### Comparison: {'agreed' if c['agreed'] else '**disputed**'}", "",
                f"| | result {c['first']} (first) | result {c['check']} (check) | |", "| --- | --- | --- | --- |"]
        for name, f in c["fields"].items():
            show = lambda v: "-" if v in (None, []) else d(", ".join(v) if isinstance(v, list) else str(v))
            out.append(f"| {name} | {show(f['first'])} | {show(f['check'])} | {'same' if f['agree'] else '**differ**'} |")
    shown_fixes = [f for f in view.get("fixes", []) if f["state"] != "refused"]
    if shown_fixes:
        out += ["", "### Fixes"]
    for f in shown_fixes:
        g, r = f.get("gate") or {}, f.get("result") or {}
        state = {"writing": "being written", "gating": "in the gate", "passed": "**gate passed**",
                 "failed": "**gate failed**", "no_patch": "no patch", "cut": "cut short"}.get(f["state"], f["state"])
        out += ["", f"**Fix {f['fix']}** · `{f['kind']}` · {f['profile']} ({f['model']}) · at `{f['commit']}` "
                    f"on `{f['branch'] or '-'}` · {state}" + (" · other values moved - read them" if g.get("neutral") else "")]
        if r.get("summary"):
            out += ["> " + line for line in d(r["summary"]).splitlines()]
        for changed in r.get("files", []):
            out.append(f"- `{d(changed['path'])}` ({changed['change']}): {d(changed['reason'])}")
        for need in r.get("outside_scope", []):
            out.append(f"- outside its scope: `{d(need['path'])}` - {d(need['what'])}")
        if g.get("run"):
            out.append(f"- gate run `{g['run']}` against `{g['reference']}`: fixed {len(g['fixed'])} of "
                       f"{len(g['fixed']) + len(g['still'])} key(s)")
            out += [f"- {d(reason)}" for reason in g.get("reasons", [])]
            if g.get("moves") or g.get("gone"):
                out.append("- also changed: " + ", ".join(f"`{d(m)}`" for m in (g["moves"] + g["gone"])[:12]))
        elif f.get("reason") and f["state"] not in ("writing", "gating"):
            out.append(f"- {d(f['reason'])}")
        for rv in [r for r in view.get("reviews", []) if r["fix"] == f["fix"]]:
            out.append(f"- review {rv['review']}: " + (f"**{rv['verdict']}** by {rv['profile']} ({rv['model']})"
                       + (f", {rv['concerns']} concern(s)" if rv["concerns"] else "") + (", with a probe" if rv["probe"] else "")
                       if rv["verdict"] else f"{rv['state']}" + (f" - {d(rv['reason'])}" if rv["reason"] else "")))
    ticks: set[str] = set()
    v = view.get("verdict")
    if view["results"]:
        given = _key(v["classification"], v["recommendation"], v.get("commit")) if v else None
        answers: dict[str, list] = {}
        for r in view["results"]:
            b = r["result_body"]
            key = _key(b.get("classification", ""), b.get("recommendation", ""), (b.get("first_bad") or {}).get("commit"))
            answers.setdefault(key, []).append(f"result {r['result']} ({r['model'] or '?'})")
        out += ["", "### Verdict", "Tick the answer that is right. If none is, comment "
                "`/verdict <classification> <recommendation> [commit]`. For `accept_baseline` the coordinator opens a "
                "baseline pull request - merging it closes this issue; otherwise close this issue.", ""]
        for key, who in answers.items():
            cl, rec, commit = _option(key)
            mark = "x" if v and (key == given or (cl, rec) == (v["classification"], v["recommendation"]) and not v.get("commit")) else " "
            if mark == "x":
                ticks.add(key)
            out.append(f"- [{mark}] `{cl}` → `{rec}`" + (f" at `{commit}`" if commit else "") + f" — {', '.join(who)} <!-- option:{key} -->")
        neither = bool(v) and not ticks
        if neither:
            ticks.add("neither")
        out.append(f"- [{'x' if neither else ' '}] Neither — comment `/verdict …` <!-- option:neither -->")
        if v:
            out += ["", f"**Recorded verdict:** `{v['classification']}` → `{v['recommendation']}`"
                        + (f" at `{v['commit'][:7]}`" if v.get("commit") else "") + f" (by {v['by']}, {v['source']})"]
            for result_id, s in v["scores"].items():
                out.append(f"- result {result_id}: " + ", ".join(f"{k} {'right' if ok else '**wrong**'}" for k, ok in s.items()
                                                               if ok is not None))
    out += ["", "---", "*Kept up to date by the devulTest coordinator. Comment `/check` to ask another model "
                       "for a blind check, `/fix [profile]` for a fix pass. Closing this issue closes the work item.*"]
    return "\n".join(out), ticks


# --- pieces -----------------------------------------------------------------------------------------

def _labels(app: github.App, repo: str) -> None:
    """Once per repository and process: the label every item's issue has, and one per status."""
    if repo in _labelled:
        return
    app.ensure_label(repo, *LABEL)
    app.ensure_label(repo, *PR_LABEL)
    for name, colour in STATUS_LABELS.items():
        app.ensure_label(repo, name, colour, f"Work item status: {name}")
    _labelled.add(repo)


def _safe(text: str) -> str:
    """An agent's text, inert in the issue: no mentions or references, no HTML comment and no task
    box - so nothing in it can pass for, or look like, one of the verdict's options."""
    text = github.defuse(text).replace("<!--", "&lt;!--")
    return TASK.sub(r"\1\\[\2]", text)


def _hash(body: str) -> str:
    return hashlib.sha256(body.encode()).hexdigest()[:16]


def _state(settings: Settings, key: str) -> str | None:
    with store.connect(settings.database) as db:
        row = db.execute("SELECT value FROM fleet_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def _set_state(settings: Settings, key: str, value: str) -> None:
    with store.connect(settings.database) as db:
        db.execute("""INSERT INTO fleet_state (key, value, updated) VALUES (?, ?, ?)
                      ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated = excluded.updated""",
                   (key, value, store.now()))


def _get_app(settings: Settings) -> github.App:
    global _app
    if _app is None:
        if settings.github is None:
            raise github.GitHubError(0, "no [github] app configured")
        _app = github.App(settings.github, on_leak=functools.partial(scrub.alarm, settings))
    return _app
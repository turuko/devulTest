"""Pull requests (4c, decisions 143-145, 151): commits the coordinator makes itself, through GitHub's
API, on branches under devultest/ - and every PR kept in step with its work item. Step 1: baseline
PRs, built when the developer's verdict says accept_baseline, from the clean CI run the coordinator
holds for each machine; only that machine's baseline file changes. Step 3a-2: fix PRs (fixprs). Also
the push watch: a push by the App's own bot outside devultest/ drains the fleet and raises an alert issue."""
from __future__ import annotations

import io
import json
import sqlite3
import threading
import time
import tomllib
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import baseline, records
from ..errors import Refused
from . import agents, events, github, issues, runs, store, work, fixprs
from .settings import Settings

SWEEP = 600                        # seconds between passes that re-read every open PR
BASELINE = "baseline"
TRIES = 5                          # a build GitHub keeps failing is given up after this many
STUCK = timedelta(minutes=10)      # a build still 'building' after this was cut off
ALERT = ("devultest-alert", "b60205", "The devulTest coordinator saw something it must never do")
CONTENT = ("checks", "measures", "warnings")


class Refusal(Exception):
    """A baseline PR that must not be built - said on the issue, not retried."""


# --- the pass --------------------------------------------------------------------------------------

def sync(settings: Settings, touched: set[tuple[str, int]] | None = None, sweep: bool = True) -> dict:
    """One pass: builds the baseline PRs verdicts want, closes those a later verdict no longer wants,
    and brings each open PR's item level with it - every open one on a sweep, otherwise those a
    webhook rang for. GitHub is never called inside a transaction."""
    done = {"built": 0, "refused": 0, "closed": 0, "synced": 0, "errors": []}
    if settings.github is None:
        return done
    with store.connect(settings.database) as db:
        cutoff = (datetime.now(timezone.utc) - STUCK).isoformat(timespec="seconds")
        for row in db.execute("SELECT id, item_id FROM prs WHERE state = 'building' AND updated < ?", (cutoff,)).fetchall():
            db.execute("UPDATE prs SET state = 'failed', reason = 'cut off while building', updated = ? WHERE id = ?",
                       (store.now(), row["id"]))
        wanted = [tuple(r) for r in db.execute(
            f"""SELECT i.id, v.id FROM items i JOIN verdicts v ON v.id = (SELECT max(id) FROM verdicts WHERE item_id = i.id)
                WHERE v.recommendation = 'accept_baseline' AND i.status != 'closed'
                  AND NOT EXISTS (SELECT 1 FROM prs p WHERE p.item_id = i.id AND p.kind = '{BASELINE}'
                                  AND (p.state IN ('building', 'open', 'merged') OR p.verdict_id = v.id))""")]
        retry = [tuple(r) for r in db.execute(
            f"""SELECT p.item_id, p.verdict_id, p.id FROM prs p JOIN items i ON i.id = p.item_id
                WHERE p.kind = '{BASELINE}' AND p.state = 'failed' AND p.attempts < {TRIES} AND i.status != 'closed'
                  AND p.verdict_id = (SELECT max(id) FROM verdicts WHERE item_id = p.item_id)
                  AND NOT EXISTS (SELECT 1 FROM prs q WHERE q.item_id = p.item_id AND q.kind = '{BASELINE}'
                                  AND q.state IN ('building', 'open', 'merged'))""")] if sweep else []
        stale = db.execute(
            f"""SELECT p.* FROM prs p JOIN verdicts v ON v.id = (SELECT max(id) FROM verdicts WHERE item_id = p.item_id)
                WHERE p.kind = '{BASELINE}' AND p.state = 'open' AND v.recommendation != 'accept_baseline'""").fetchall()
        rang = touched or set()
        live = [r for r in db.execute("SELECT * FROM prs WHERE state IN ('open', 'closed') AND number IS NOT NULL")
                if (r["state"] == "open" and sweep) or (r["repo"], r["number"]) in rang]
    for item_id, verdict_id in wanted:
        _count(done, build(settings, item_id, verdict_id, "coordinator"))
    for item_id, verdict_id, row_id in retry:
        _count(done, build(settings, item_id, verdict_id, "coordinator", row_id))
    for row in stale:
        try:
            _supersede(settings, row)
            done["closed"] += 1
        except github.GitHubError as e:
            done["errors"].append(f"PR {row['url']}: {e}")
    fixprs.sync(settings, done, sweep)
    for row in live:
        try:
            refresh(settings, row["id"])
            done["synced"] += 1
        except github.GitHubError as e:
            done["errors"].append(f"PR {row['url']}: {e}")
    return done


class Builder(threading.Thread):
    def __init__(self, settings: Settings):
        super().__init__(name="devultest-prs", daemon=True)
        self.settings = settings

    def run(self) -> None:
        waiter = events.BUS.subscribe("db", "pulls")
        touched: set[tuple[str, int]] = set()
        last_sweep = 0.0
        while True:
            sweep = time.monotonic() - last_sweep >= SWEEP
            try:
                for error in sync(self.settings, touched, sweep)["errors"]:
                    print(f"prs: {error}", flush=True)
                touched = set()
            except Exception:
                traceback.print_exc()
            if sweep:
                last_sweep = time.monotonic()
            came = waiter.wait(max(1.0, SWEEP - (time.monotonic() - last_sweep)))
            touched |= {payload for topic, payload in came if topic == "pulls" and isinstance(payload, tuple)}
            time.sleep(0.2)             # a burst of commits is one pass


# --- a baseline PR ---------------------------------------------------------------------------------

def build_now(settings: Settings, item_id: int, actor: str) -> dict:
    """`fleet work baseline <n>`: builds one now - only on a verdict that says accept_baseline (143)."""
    if settings.github is None:
        raise Refused("no [github] app configured")
    with store.connect(settings.database) as db:
        work._get(db, item_id)
        v = db.execute("SELECT id, recommendation FROM verdicts WHERE item_id = ? ORDER BY id DESC LIMIT 1",
                       (item_id,)).fetchone()
        if v is None or v["recommendation"] != "accept_baseline":
            raise Refused(f"item #{item_id}'s verdict is not accept_baseline - give that verdict first "
                          f"(fleet work verdict {item_id} … --recommendation accept_baseline)")
        live = db.execute(f"SELECT url, state FROM prs WHERE item_id = ? AND kind = '{BASELINE}' AND state IN "
                          "('building', 'open', 'merged') ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
        if live is not None:
            raise Refused(f"item #{item_id} has a baseline PR already: {live['url'] or 'being built'} ({live['state']})")
    return build(settings, item_id, v["id"], actor)


def build(settings: Settings, item_id: int, verdict_id: int, actor: str, row_id: int | None = None) -> dict:
    """Builds one baseline PR, recording each step on the item. Returns what became of it."""
    now = store.now()
    try:
        with store.connect(settings.database) as db:
            if row_id is None:
                row_id = store.inserted(db.execute(
                    f"""INSERT INTO prs (item_id, kind, verdict_id, state, attempts, created, updated)
                        VALUES (?, '{BASELINE}', ?, 'building', 1, ?, ?)""", (item_id, verdict_id, now, now)))
            else:
                db.execute("UPDATE prs SET state = 'building', attempts = attempts + 1, updated = ? WHERE id = ?",
                           (now, row_id))
            try:
                plan, refusal = _plan(settings, db, item_id, verdict_id), None
            except Refusal as e:                 # caught here, so the row recording the attempt is kept
                plan, refusal = None, str(e)
    except sqlite3.IntegrityError:
        return {"item": item_id, "state": "building", "reason": "another pass is building it"}
    if refusal is not None or plan is None:
        return _end(settings, row_id, item_id, "refused", refusal or "nothing to build")
    try:
        built = _build(settings, plan)
    except Refusal as e:
        return _end(settings, row_id, item_id, "refused", str(e))
    except (github.GitHubError, RuntimeError, OSError) as e:
        return _end(settings, row_id, item_id, "failed", str(e))
    with store.connect(settings.database) as db:
        db.execute("""UPDATE prs SET state = 'open', repo = ?, number = ?, url = ?, branch = ?, base = ?, head_sha = ?,
                      reason = NULL, updated = ? WHERE id = ?""",
                   (built["repo"], built["number"], built["url"], built["branch"], built["base"], built["head"],
                    store.now(), row_id))
        work._event(db, item_id, store.now(), "pr opened", actor,
                    detail=f"baseline, {', '.join(built['machines'])} into {built['base']}: {built['url']}"
                    + (f" - still to accept: {', '.join(built['skipped'])}" if built["skipped"] else ""))
    return {"item": item_id, "state": "open", **built}


def _plan(settings: Settings, db: sqlite3.Connection, item_id: int, verdict_id: int) -> dict:
    """What the PR is made of, read in one transaction: the item, its verdict, and for each machine
    the latest clean CI run that carries it."""
    item = work._get(db, item_id)
    project = settings.projects.get(item["project"])
    if project is None:
        raise Refusal(f"this coordinator has no repository for '{item['project']}'")
    if item["kind"] == "broken":
        raise Refusal("a broken suite has no results to accept - fix what broke it")
    found = db.execute(
        """SELECT r.*, s.status AS suite_status FROM item_runs ir JOIN runs r ON r.id = ir.run_id
           LEFT JOIN suites s ON s.run_id = r.id AND s.name = ?
           WHERE ir.item_id = ? AND r.source = 'ci' AND coalesce(r.dirty, 0) = 0
           ORDER BY r.started DESC, r.id DESC""", (item["suite"], item_id)).fetchall()
    if not found:
        raise Refusal("no clean CI run carries this item - a baseline is accepted only from one")
    latest: dict[str, sqlite3.Row] = {}
    for r in found:
        latest.setdefault(r["machine"], r)
    target = found[0]["branch"]
    if not target:
        raise Refusal(f"run {found[0]['run']} has no branch to accept into")
    chosen = [r for r in latest.values() if r["branch"] == target]
    for r in chosen:
        if r["suite_status"] != "pass":
            raise Refusal(f"'{item['suite']}' ended in {r['suite_status'] or 'nothing'} in run {r['run']} on {r['machine']} "
                          "- a baseline never accepts a failure")
    moves = {r["machine"]: [dict(d) for d in db.execute(
        "SELECT kind, key, params, before, after, unit FROM differences WHERE run_id = ? AND suite = ? ORDER BY rowid",
        (r["id"], item["suite"]))] for r in chosen}
    v = db.execute("SELECT * FROM verdicts WHERE id = ?", (verdict_id,)).fetchone()
    last = db.execute("SELECT result FROM results WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
    return {"item": item_id, "suite": item["suite"], "project": project, "target": target,
            "runs": [dict(r) for r in chosen],
            "skipped": sorted(f"{m} (latest run on {r['branch'] or 'no branch'})" for m, r in latest.items()
                              if r["branch"] != target),
            "moves": moves, "verdict": dict(v), "summary": json.loads(last["result"]).get("summary", "") if last else "",
            "issue": item["issue_number"], "issue_url": item["issue_url"]}


def _build(settings: Settings, plan: dict) -> dict:
    """The files from the stored runs and the coordinator's checkout; the commits, branch and PR
    through the API. Refuses a stale baseline, and a PR that would change anything else."""
    app = issues._get_app(settings)
    project, suite = plan["project"], plan["suite"]
    repo = github.repo_of(project.repository)
    log = io.StringIO()
    files: list[tuple[dict, str, str, str | None]] = []           # run, path, text, the blob at the run's commit
    with runs.GIT_LOCK:
        root = runs.ensure_checkout(settings, project, log)
        runs.fetch_if_stale(project, root, log)
        git = lambda *a: runs._git(project, list(a), root, log, check=False)
        for run in plan["runs"]:
            sha = run["commit_sha"]
            if not git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"):
                runs._git(project, ["fetch", "--prune", "--tags", "--force", "origin"], root, log)
                if not git("rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}"):
                    raise Refusal(f"commit {sha[:7]} of run {run['run']} is not in {repo}")
            try:
                paths = tomllib.loads(git("show", f"{sha}:devultest.toml") or "").get("paths", {})
            except tomllib.TOMLDecodeError as e:
                raise Refusal(f"devultest.toml at {sha[:7]} does not read: {e}") from e
            folder = str(paths.get("baselines", "devultest/baselines")).strip("/")
            path = f"{folder}/{run['machine']}/{suite}.json"
            files.append((run, path, folder, git("rev-parse", "--verify", "--quiet", f"{sha}:{path}") or None))
    commits: list[tuple[dict, str, str]] = []                       # run, path, text
    skipped = list(plan["skipped"])
    for run, path, folder, blob in files:
        if not path.startswith(f"{folder}/{run['machine']}/") or not path.endswith(".json") or ".." in path:
            raise Refusal(f"refused: {path} is not a baseline of {run['machine']}")      # only Baselines/ (132)
        results = records.read(Path(run["folder"]) / f"{suite}.jsonl")
        if results is None or results.problems:
            raise Refusal(f"run {run['run']}'s {suite}.jsonl is missing or damaged")
        manifest = json.loads((Path(run["folder"]) / "run.json").read_text(encoding="utf-8"))
        snap = baseline.snapshot(results)
        there = app.file(repo, path, plan["target"])
        if (there[0] if there else None) != blob:
            raise Refusal(f"the {run['machine']} baseline on {plan['target']} changed since run {run['run']} was made "
                          "- let CI run on the branch's head, then give the verdict again")
        if there is not None:
            try:
                current = json.loads(there[1])
            except ValueError:
                current = {}
            if {k: current.get(k) for k in CONTENT} == {k: snap[k] for k in CONTENT}:
                skipped.append(f"{run['machine']} (already matches)")
                continue
        text = baseline.render(snap, suite=suite, machine=run["machine"], run_id=run["run"], git=manifest["git"],
                               header=results.header or {})
        commits.append((run, path, text))
    if not commits:
        raise Refusal("every baseline already matches its run - there is nothing to accept")
    head = app.branch_head(repo, plan["target"])
    if head is None:
        raise Refusal(f"the branch {plan['target']} is gone")
    tree, parent = app.tree_of(repo, head), head
    machines = []
    for run, path, text in commits:
        tree = app.tree_with(repo, tree, {path: text})
        parent = app.commit_on(repo, f"Accept the {suite} baseline on {run['machine']} from run {run['run']}\n\n"
                                     f"Work item {plan['item']}"
                                     + (f" ({plan['issue_url']})" if plan["issue_url"] else "")
                                     + ". Built by the devulTest coordinator from the run's own results.", tree, parent)
        machines.append(run["machine"])
    for n in range(1, 20):
        branch = f"devultest/baseline-item-{plan['item']}" + (f"-{n}" if n > 1 else "")
        if app.create_branch(repo, branch, parent):
            break
    else:
        raise Refusal("no free branch name under devultest/baseline-item-…")
    closes = app.default_branch(repo) == plan["target"]
    pr = app.open_pull(repo, f"Baseline: {suite} on {', '.join(machines)} (item {plan['item']})", branch,
                       plan["target"], _body(plan, machines, skipped, [p for _, p, _ in commits], closes))
    return {"repo": repo, "number": pr["number"], "url": pr["url"], "branch": branch, "base": plan["target"],
            "head": pr["head"], "machines": machines, "skipped": skipped}


def _body(plan: dict, machines: list[str], skipped: list[str], paths: list[str], closes: bool) -> str:
    d = issues._safe
    v = plan["verdict"]
    issue = f"#{plan['issue']}" if plan["issue"] else f"coordinator item {plan['item']}"
    out = [f"Accepts the `{plan['suite']}` baseline on {', '.join(machines)} for {issue} (coordinator item {plan['item']}).",
           "", f"**Verdict:** `{v['classification']}` → `{v['recommendation']}` (by {d(v['given_by'])}, {v['source']})",
           "", "### What it accepts"]
    for machine in machines:
        moves = plan["moves"].get(machine) or []
        out += ["", f"**{machine}**"] if len(machines) > 1 else []
        if not moves:
            out.append("- the run's results, as recorded (no differences were indexed for this run)")
        for m in moves[:40]:
            params = f" `{m['params']}`" if m["params"] and m["params"] != "{}" else ""
            out.append(f"- {m['kind']} `{d(m['key'])}`{params}: {d(str(m['before']))} → {d(str(m['after']))}"
                       + (f" {d(m['unit'])}" if m["unit"] else ""))
        if len(moves) > 40:
            out.append(f"- … and {len(moves) - 40} more")
    out += ["", "### From these runs"]
    for r in plan["runs"]:
        out.append(f"- `{r['run']}` · {r['machine']} · {r['branch']} · `{(r['commit_sha'] or '')[:7]}`"
                   + (f" · [CI]({r['ci_url']})" if r.get("ci_url") else ""))
    if skipped:
        out += ["", "**Still to accept:** " + ", ".join(skipped)]
    if plan["summary"]:
        out += ["", "### The triage", ""] + ["> " + line for line in d(plan["summary"]).splitlines()]
    out += ["", "---", "*Built by the devulTest coordinator from the runs' own results; it changes only "
            + ", ".join(f"`{p}`" for p in paths) + ". Mark it ready for review and merge it to accept the baseline, "
            "or close it to decline.*"]
    if closes and plan["issue"]:
        out += ["", f"Closes #{plan['issue']}"]
    return "\n".join(out)


def _end(settings: Settings, row_id: int, item_id: int, state: str, reason: str, kind: str = BASELINE) -> dict:
    with store.connect(settings.database) as db:
        attempts = db.execute("SELECT attempts FROM prs WHERE id = ?", (row_id,)).fetchone()["attempts"]
        db.execute("UPDATE prs SET state = ?, reason = ?, updated = ? WHERE id = ?", (state, reason, store.now(), row_id))
        if state == "refused" or attempts in (1, TRIES):      # a failure said once, and once more when given up
            work._event(db, item_id, store.now(), "pr refused" if state == "refused" else "pr failed", "coordinator",
                        detail=f"{kind}: {reason}" + (" - given up" if state == "failed" and attempts >= TRIES else ""))
    return {"item": item_id, "state": state, "reason": reason}


def _count(done: dict, result: dict) -> None:
    if result["state"] == "open":
        done["built"] += 1
    elif result["state"] == "refused":
        done["refused"] += 1
    elif result["state"] == "failed":
        done["errors"].append(f"item {result['item']}: {result['reason']}")


# --- keeping a PR and its item in step (145) ------------------------------------------------------

def refresh(settings: Settings, row_id: int) -> None:
    """Reads the PR back - a doorbell, as issues are: merged closes the item, closed unmerged leaves
    it as it was, and a head the coordinator did not make means a person pushed: hands off."""
    with store.connect(settings.database) as db:
        row = db.execute("SELECT * FROM prs WHERE id = ?", (row_id,)).fetchone()
    pr = issues._get_app(settings).pull(row["repo"], row["number"])
    head, now = (pr.get("head") or {}).get("sha"), store.now()
    with store.connect(settings.database) as db:
        row = db.execute("SELECT * FROM prs WHERE id = ?", (row_id,)).fetchone()
        human = row["human"]
        if head and head != row["head_sha"] and not human:
            human = 1
            work._event(db, row["item_id"], now, "pr pushed", "coordinator",
                        detail=f"{row['url']} has a commit the coordinator did not make - it leaves {row['branch']} alone")
        state = row["state"]
        if pr.get("merged") and state != "merged":
            state = "merged"
            work._event(db, row["item_id"], now, "pr merged", "coordinator", detail=f"{row['kind']}: {row['url']}")
            if work._get(db, row["item_id"])["status"] != "closed":
                work.close(db, row["item_id"], "github", f"{row['kind']} accepted in {row['url']}")
            fixprs.outcome(db, row, merged=True, body=pr.get("body") or "")
        elif pr.get("state") == "closed" and not pr.get("merged") and state == "open":
            state = "closed"
            fixprs.outcome(db, row, merged=False, body=pr.get("body") or "")
            work._event(db, row["item_id"], now, "pr closed", "coordinator",
                        detail=f"{row['url']} closed without merging - the item stays as it is")
        elif pr.get("state") == "open" and state == "closed":
            state = "open"
            work._event(db, row["item_id"], now, "pr reopened", "coordinator", detail=row["url"])
        if state == "open":
            fixprs.ticks(db, row, pr.get("body") or "")
        db.execute("UPDATE prs SET state = ?, human = ?, head_sha = coalesce(?, head_sha), updated = ? WHERE id = ?",
                   (state, human, head, now, row_id))


def _supersede(settings: Settings, row: sqlite3.Row) -> None:
    """A later verdict no longer says accept_baseline: the coordinator's draft is closed."""
    issues._get_app(settings).close_pull(row["repo"], row["number"])
    with store.connect(settings.database) as db:
        v = db.execute("SELECT recommendation FROM verdicts WHERE item_id = ? ORDER BY id DESC LIMIT 1",
                       (row["item_id"],)).fetchone()
        db.execute("UPDATE prs SET state = 'superseded', updated = ? WHERE id = ?", (store.now(), row["id"]))
        work._event(db, row["item_id"], store.now(), "pr closed", "coordinator",
                    detail=f"{row['url']}: the verdict is now {v['recommendation']}, so the baseline PR was closed")


# --- the push watch (151) ---------------------------------------------------------------------------

def watch_push(settings: Settings, repo: str, ref: str, sender: str, after: str) -> str:
    """Every push GitHub reports: one by the App's own bot outside devultest/ must never happen - the
    fleet is drained and an alert issue opened. Anyone else's push is not this watch's business."""
    if settings.github is None:
        return "no app"
    app = issues._get_app(settings)
    try:
        bot = app.bot_login()
    except github.GitHubError as e:
        print(f"push watch: cannot tell the App's own login: {e}", flush=True)
        return "unknown bot"
    if sender.lower() != bot.lower():
        return "not the App"
    if ref.startswith(f"refs/heads/{github.OURS}"):
        return "the App, on its own branch"
    with store.connect(settings.database) as db:
        agents.set_state(db, "drained", "1")
    print(f"ALERT: the App pushed {after[:7]} to {ref} in {repo} - fleet drained", flush=True)
    try:
        app.ensure_label(repo, *ALERT)
        app.open_issue(repo, f"devulTest alert: the coordinator's App pushed to {ref}",
                       f"GitHub reports a push by `{bot}` to `{ref}` in `{repo}` (commit `{after}`).\n\n"
                       "The coordinator only ever writes branches under `devultest/`, so this must not happen. "
                       "**The fleet is drained:** no agents start. Check the commit and the coordinator's log, then "
                       "`devultest fleet resume` on the VPS.", [ALERT[0]])
    except github.GitHubError as e:
        print(f"ALERT: could not open the alert issue: {e}", flush=True)
    return "ALERT: drained"
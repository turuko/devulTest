"""Fix pull requests (4c step 3a-2, decisions 180, 182, 187, 189-192; the review, 3b, 193-199): a fix
whose gate passed, once its review is in, becomes a draft PR - its final patch committed through
GitHub's API by the App on `devultest/fix-item-<n>`, cut from the commit the gate proved, into the
branch the item was seen on - with the gate and the review posted as check runs on it. Agent-written
bytes leave the VPS here: every file passes the scrub in the App's one request path, and a hit refuses
the PR for good. CI on the branch waits for the developer (`tests.yml` ignores `devultest/fix-*`). A
merge counts 1 for the writer, a PR the developer closes 0; a later verdict that no longer wants a fix
closes the draft and leaves the writer's ½. The reviewer is scored from the developer's ticks (197)."""
from __future__ import annotations

import difflib
import json
import re
import sqlite3

from ..errors import Refused
from . import fixes, github, issues, patch, reviews, store, work
from .settings import Settings

FIX = "fix"
CHECK = "devultest gate"
REVIEW_CHECK = "devultest review"
TRIES = 5                                   # a build GitHub keeps failing is given up after this many
MERGED, CLOSED = 1.0, 0.0                   # a writer's outcome when its PR is merged or closed by a person (185)


class Refusal(Exception):
    """A fix PR that must not be built - said on the issue, not retried."""


# --- what the pass does -----------------------------------------------------------------------------

def sync(settings: Settings, done: dict, sweep: bool) -> None:
    """Prs' pass, for fixes: builds the PRs passed fixes want (and retries failed builds on a sweep),
    closes the drafts a later verdict no longer wants (189), and comments once on a PR whose item
    cleared (190). GitHub is never called inside a transaction."""
    with store.connect(settings.database) as db:
        wanted = [r["id"] for r in db.execute(
            f"""SELECT f.id FROM fixes f JOIN items i ON i.id = f.item_id
                WHERE f.state = 'passed' AND i.status != 'closed'
                  AND EXISTS (SELECT 1 FROM reviews r WHERE r.fix_id = f.id AND r.state IN {reviews.ENDED})
                  AND NOT EXISTS (SELECT 1 FROM reviews r WHERE r.fix_id = f.id AND r.state = 'reviewing')
                  AND NOT EXISTS (SELECT 1 FROM prs p WHERE p.fix_id = f.id)
                  AND NOT EXISTS (SELECT 1 FROM prs p WHERE p.item_id = f.item_id AND p.kind = '{FIX}'
                                  AND p.state IN ('building', 'open'))
                ORDER BY f.id""")]
        retry = [(r["fix_id"], r["id"]) for r in db.execute(
            f"""SELECT p.* FROM prs p JOIN items i ON i.id = p.item_id
                WHERE p.kind = '{FIX}' AND p.state = 'failed' AND p.attempts < {TRIES} AND i.status != 'closed'
                  AND NOT EXISTS (SELECT 1 FROM prs q WHERE q.item_id = p.item_id AND q.kind = '{FIX}'
                                  AND q.state IN ('building', 'open'))""")] if sweep else []
        live = db.execute(f"SELECT * FROM prs WHERE kind = '{FIX}' AND state = 'open'").fetchall()
        stale, cleared = [], []
        for row in live:
            item = work._get(db, row["item_id"])
            kind, why = fixes.kind_for(db, item, asked=True)
            v = db.execute("SELECT 1 FROM verdicts WHERE item_id = ?", (row["item_id"],)).fetchone()
            if v is not None and kind is None:                        # only a verdict takes a fix back (189)
                stale.append((row, why))
            elif item["status"] == "cleared" and not row["cleared_said"]:
                cleared.append(row)
    for fix_id in wanted:
        _count(done, build(settings, fix_id, "coordinator"))
    for fix_id, row_id in retry:
        _count(done, build(settings, fix_id, "coordinator", row_id))
    app = issues._get_app(settings) if stale or cleared else None
    for row, why in stale:
        try:
            assert app is not None
            app.comment(row["repo"], row["number"], f"Closed by the devulTest coordinator: {why}.")
            app.close_pull(row["repo"], row["number"])
            with store.connect(settings.database) as db:
                db.execute("UPDATE prs SET state = 'superseded', updated = ? WHERE id = ?", (store.now(), row["id"]))
                work._event(db, row["item_id"], store.now(), "pr closed", "coordinator",
                            detail=f"{row['url']}: {why}, so the fix PR was closed - its writer keeps its outcome")
            done["closed"] += 1
        except github.GitHubError as e:
            done["errors"].append(f"PR {row['url']}: {e}")
    for row in cleared:
        try:
            assert app is not None
            run = _clearing_run(settings, row["item_id"])
            app.comment(row["repo"], row["number"],
                        f"The work item cleared{f' on run `{run}`' if run else ''}: CI no longer shows what this PR "
                        "fixes, so it may no longer be needed. It stays open - merge or close it as you see fit.")
            with store.connect(settings.database) as db:
                db.execute("UPDATE prs SET cleared_said = 1, updated = ? WHERE id = ?", (store.now(), row["id"]))
        except github.GitHubError as e:
            done["errors"].append(f"PR {row['url']}: {e}")


def outcome(db: sqlite3.Connection, row: sqlite3.Row, merged: bool, body: str = "") -> None:
    """A fix PR's end decides its writer's outcome (185): merged 1, closed unmerged by a person 0 - and
    its reviewer's, from the developer's ticks on its concerns (197)."""
    if row["kind"] == FIX and row["fix_id"] is not None:
        db.execute("UPDATE fixes SET outcome = ?, updated = ? WHERE id = ?",
                   (MERGED if merged else CLOSED, store.now(), row["fix_id"]))
        reviews.score(db, row["fix_id"], merged, body)


def ticks(db: sqlite3.Connection, row: sqlite3.Row, body: str) -> None:
    """The ticks on an open fix PR's concerns, kept as they stand - a later /fix is told them (198)."""
    if row["kind"] == FIX and row["fix_id"] is not None:
        ticked = reviews.ticks_in(body)
        for r in db.execute("SELECT id FROM reviews WHERE fix_id = ? AND state = 'done'", (row["fix_id"],)).fetchall():
            db.execute("UPDATE reviews SET ticks = ? WHERE id = ?", (json.dumps(sorted(ticked.get(r["id"], []))), r["id"]))


def build_now(settings: Settings, item_id: int, actor: str) -> dict:
    """`fleet work fixpr <n>`: the PR for the item's newest passed fix, now."""
    with store.connect(settings.database) as db:
        work._get(db, item_id)
        fix = db.execute("SELECT id FROM fixes WHERE item_id = ? AND state = 'passed' ORDER BY id DESC LIMIT 1",
                         (item_id,)).fetchone()
        if fix is None:
            raise Refused(f"item #{item_id} has no fix whose gate passed")
        live = db.execute(f"SELECT url, state FROM prs WHERE item_id = ? AND kind = '{FIX}' AND state IN "
                          "('building', 'open', 'merged') ORDER BY id DESC LIMIT 1", (item_id,)).fetchone()
        if live is not None:
            raise Refused(f"item #{item_id} has a fix PR already: {live['url'] or 'being built'} ({live['state']})")
    return build(settings, fix["id"], actor)


def build(settings: Settings, fix_id: int, actor: str, row_id: int | None = None) -> dict:
    """Builds one fix PR and its check run, recording each step on the item."""
    from . import prs
    now = store.now()
    try:
        with store.connect(settings.database) as db:
            item_id = db.execute("SELECT item_id FROM fixes WHERE id = ?", (fix_id,)).fetchone()["item_id"]
            if row_id is None:
                row_id = store.inserted(db.execute(
                    f"""INSERT INTO prs (item_id, kind, fix_id, state, attempts, created, updated)
                        VALUES (?, '{FIX}', ?, 'building', 1, ?, ?)""", (item_id, fix_id, now, now)))
            else:
                db.execute("UPDATE prs SET state = 'building', attempts = attempts + 1, updated = ? WHERE id = ?",
                           (now, row_id))
            try:
                plan, refusal = _plan(settings, db, fix_id), None
            except Refusal as e:
                plan, refusal = None, str(e)
    except sqlite3.IntegrityError:
        return {"item": None, "state": "building", "reason": "another pass is building it"}
    if refusal is not None or plan is None:
        return prs._end(settings, row_id, item_id, "refused", refusal or "nothing to build", FIX)
    try:
        built = _build(settings, plan)
    except Refusal as e:
        return prs._end(settings, row_id, item_id, "refused", str(e), FIX)
    except github.Leak as e:                       # never retried: it would send the same text again (172)
        return prs._end(settings, row_id, item_id, "refused", str(e), FIX)
    except (github.GitHubError, RuntimeError, OSError) as e:
        return prs._end(settings, row_id, item_id, "failed", str(e), FIX)
    with store.connect(settings.database) as db:
        db.execute("""UPDATE prs SET state = 'open', repo = ?, number = ?, url = ?, branch = ?, base = ?, head_sha = ?,
                      check_run = ?, reason = ?, updated = ? WHERE id = ?""",
                   (built["repo"], built["number"], built["url"], built["branch"], built["base"], built["head"],
                    built["check"], built["check_error"], store.now(), row_id))
        work._event(db, item_id, store.now(), "pr opened", actor,
                    detail=f"fix #{fix_id} into {built['base']}: {built['url']} - check '{CHECK}' "
                           + (f"{built['conclusion']}" if built["check"] else f"not posted: {built['check_error']}"))
    return {"item": item_id, "state": "open", **built}


# --- what a fix PR is made of ---------------------------------------------------------------------

def _plan(settings: Settings, db: sqlite3.Connection, fix_id: int) -> dict:
    fix = db.execute("SELECT * FROM fixes WHERE id = ?", (fix_id,)).fetchone()
    if fix is None or fix["state"] != "passed" or not fix["patch_id"] or not fix["gate"]:
        raise Refusal(f"fix #{fix_id} has no passed gate and final patch")
    item = work._get(db, fix["item_id"])
    project = settings.projects.get(item["project"])
    if project is None:
        raise Refusal(f"this coordinator has no repository for '{item['project']}'")
    if not fix["branch"]:
        raise Refusal("the fix's reference run has no branch to open a PR into")
    header, changes = patch.load(db, fix["patch_id"])
    guarded, inside = patch.rules(project, _checkout(settings, project), fix["commit_sha"], fix["kind"])
    hit = sorted({c.path for c in changes for g in guarded if c.path == g or c.path.startswith(g + "/")})
    outside = sorted(c.path for c in changes if inside is not None and not c.path.startswith(inside + "/"))
    if hit or outside:                                     # checked again: the patch is the coordinator's to send
        raise Refusal(f"the patch touches paths a {fix['kind']} may not: {', '.join((hit + outside)[:5])}")
    lease = db.execute("SELECT * FROM leases WHERE id = ?", (fix["lease_id"],)).fetchone()
    triage = [{"pass": r["pass"], "model": r["model"], **json.loads(r["result"])} for r in db.execute(
        "SELECT * FROM results WHERE item_id = ? AND skill = 'triage' ORDER BY id", (item["id"],))]
    verdict = db.execute("SELECT * FROM verdicts WHERE item_id = ? ORDER BY id DESC LIMIT 1", (item["id"],)).fetchone()
    result = json.loads(fix["result"]) if fix["result"] else {}
    tests = [dict(r) for r in db.execute(
        "SELECT id, status, run, suites FROM requests WHERE lease_id = ? ORDER BY id", (fix["lease_id"],))]
    review = db.execute("SELECT * FROM reviews WHERE fix_id = ? ORDER BY id DESC LIMIT 1", (fix_id,)).fetchone()
    probe, probe_runs = [], []
    if review is not None and review["probe_patch_id"]:
        probe = patch.load(db, review["probe_patch_id"])[1]
    if review is not None and review["lease_id"]:
        probe_runs = [dict(r) for r in db.execute(
            """SELECT q.id, q.status, q.run, q.suites, p.kind FROM requests q JOIN patches p ON p.id = q.patch_id
               WHERE q.lease_id = ? ORDER BY q.id""", (review["lease_id"],))]
    return {"fix": dict(fix), "item": dict(item), "project": project, "changes": changes, "patch": header,
            "lease": dict(lease) if lease else {}, "triage": triage, "verdict": dict(verdict) if verdict else None,
            "result": result, "gate": json.loads(fix["gate"]), "tests": tests,
            "review": dict(review) if review else None, "probe": probe, "probe_runs": probe_runs,
            "old": {c.path: _old(settings, project, fix["commit_sha"], c.path) for c in probe if c.kind != "added"}}


def _build(settings: Settings, plan: dict) -> dict:
    """The commit, branch, draft PR and check run, through the API (144). The branch is cut from the
    commit the gate proved - never rebased (192)."""
    app = issues._get_app(settings)
    fix, item = plan["fix"], plan["item"]
    repo = github.repo_of(plan["project"].repository)
    base = fix["branch"]
    head_now = app.branch_head(repo, base)
    if head_now is None:
        raise Refusal(f"the branch {base} is gone")
    entries = []
    for c in plan["changes"]:
        if c.data is None:
            entries.append({"path": c.path, "mode": "100644", "sha": None})
            continue
        try:
            entries.append({"path": c.path, "mode": c.mode, "content": c.data.decode("utf-8")})
        except UnicodeDecodeError:
            entries.append({"path": c.path, "mode": c.mode, "sha": app.blob(repo, c.data)})
    tree = app.tree_from(repo, app.tree_of(repo, fix["commit_sha"]), entries)
    commit = app.commit_on(repo, _message(plan), tree, fix["commit_sha"])
    for n in range(1, 20):
        branch = f"devultest/fix-item-{item['id']}" + (f"-{n}" if n > 1 else "")
        if app.create_branch(repo, branch, commit):
            break
    else:
        raise Refusal("no free branch name under devultest/fix-item-…")
    closes = app.default_branch(repo) == base
    pr = app.open_pull(repo, _title(plan), branch, base, _body(plan, branch, head_now, closes))
    gate = plan["gate"]
    conclusion = "neutral" if gate.get("neutral") else "success"
    check, check_error = None, None
    try:
        check = app.check_run(repo, pr["head"], CHECK, conclusion, _check_title(gate), _check_summary(plan))
        title, summary = _review_check(plan)
        app.check_run(repo, pr["head"], REVIEW_CHECK, "success" if title.startswith("Approved") else "neutral",
                      title, summary)
    except github.Leak:
        raise
    except github.GitHubError as e:                       # the PR stands; the check is said to be missing
        check_error = str(e)
    return {"repo": repo, "number": pr["number"], "url": pr["url"], "branch": branch, "base": base,
            "head": pr["head"], "check": check, "check_error": check_error, "conclusion": conclusion}


def _first_sentence(text: str, limit: int = 60) -> str:
    sentence = re.split(r"(?<=[.!?])\s", (text or "").strip(), maxsplit=1)[0].rstrip(".")
    sentence = github.defuse(" ".join(sentence.split()))
    return sentence if len(sentence) <= limit else sentence[:limit - 1].rstrip() + "…"


def _message(plan: dict) -> str:
    """`Fix work item <n>: <the agent's first sentence>` and trailers (191) - the item's number, not a
    `#` that GitHub would link to whichever issue or PR carries it."""
    fix, item, lease, gate = plan["fix"], plan["item"], plan["lease"], plan["gate"]
    subject = f"Fix work item {item['id']}: {_first_sentence(plan['result'].get('summary', ''))}"
    trailers = [f"Fix-Writer: {fix['profile']} ({fix['model']}, {fix['harness']})",
                f"Fix: {fix['id']}, lease {fix['lease_id']}, patch {plan['patch']['hash']}",
                f"Gate-Run: {gate['run']} (passed against {gate['reference']})",
                f"Work-Item: {item['id']}" + (f" ({item['issue_url']})" if item.get("issue_url") else "")]
    if lease.get("cost_usd") is not None:
        trailers.append(f"Fix-Cost: ${lease['cost_usd']:.2f}")
    return f"{subject}\n\nWritten by an agent of the devulTest coordinator and gated by its own run of every " \
           f"suite; committed by the coordinator's App.\n\n" + "\n".join(trailers)


def _title(plan: dict) -> str:
    """From the item, not the agent's sentence (199): `Fix: damage - item 8 (fix_code, since 5e41d7d)`."""
    first = next((((t.get("first_bad") or {}).get("commit")) for t in plan["triage"] if t.get("first_bad")), None)
    return f"Fix: {plan['item']['suite']} - item {plan['item']['id']} ({plan['fix']['kind']}" \
           + (f", since {first[:7]}" if first else "") + ")"


def _body(plan: dict, branch: str, head_now: str, closes: bool) -> str:
    """The PR's body (180): what it fixes and why, every file with the agent's reason, what the gate
    showed, the agent's own runs, the review (3b), and how to run CI. Agent text made inert."""
    d = issues._safe
    fix, item, gate, result = plan["fix"], plan["item"], plan["gate"], plan["result"]
    issue = f"#{item['issue_number']}" if item.get("issue_number") else f"coordinator item {item['id']}"
    out = [f"A fix for {issue} (coordinator item {item['id']}, suite `{item['suite']}`), written by "
           f"**{fix['profile']}** ({fix['model']}, {fix['harness']}) and gated by the coordinator. "
           "**Read every line before you run anything from it.**", "",
           f"**Why a fix:** {d(fix['why'])}"]
    v = plan["verdict"]
    if v:
        out.append(f"**Verdict:** `{v['classification']}` → `{v['recommendation']}` (by {d(v['given_by'])})")
    for t in plan["triage"]:
        out.append(f"**Triage ({t['pass']}, {t['model']}):** `{t.get('classification')}` → `{t.get('recommendation')}`")
    out += ["", "### What it changes"]
    told = {f["path"]: f for f in result.get("files", [])}
    for c in plan["changes"]:
        reason = told.get(c.path, {}).get("reason")
        out.append(f"- `{d(c.path)}` ({c.kind}): " + (d(reason) if reason else "_the agent gave no reason for this file_"))
    if result.get("summary"):
        out += ["", "> " + "\n> ".join(d(result["summary"]).splitlines())]
    if result.get("outside_scope"):
        out += ["", "**Outside its scope** - changes the agent needed but was not allowed to make:"]
        out += [f"- `{d(o['path'])}`: {d(o['what'])}" for o in result["outside_scope"]]
    if result.get("risks"):
        out += ["", "**Risks it names:**"] + [f"- {d(r)}" for r in result["risks"]]
    if result.get("open_questions"):
        out += ["", "**Open questions:**"] + [f"- {d(q)}" for q in result["open_questions"]]
    out += ["", "### The gate",
            f"The coordinator ran this patch over every suite (run `{gate['run']}`) against the CI run that showed "
            f"the item at the same commit (`{gate['reference']}`): **fixed {len(gate['fixed'])} of "
            f"{len(gate['fixed']) + len(gate['still'])} key(s)**, nothing newly failing, no check vanished."]
    if gate.get("moves") or gate.get("gone"):
        out += ["", "**Also changed - read these before merging:**"]
        out += [f"- `{d(m)}`" for m in (gate.get("moves") or []) + (gate.get("gone") or [])][:40]
    if gate.get("unexplained"):
        out += ["", "**In the patch but not in the agent's result:** " + ", ".join(f"`{d(p)}`" for p in gate["unexplained"])]
    out += ["", "### The agent's own runs"]
    named = set(result.get("test_runs") or [])
    out += [f"- request {t['id']}: {t['status']}, suites {', '.join(json.loads(t['suites'])) or 'all'}"
            + (f", run `{t['run']}`" if t["run"] else "") + (" - cited in its result" if t["id"] in named else "")
            for t in plan["tests"]] or ["- none"]
    out += ["", "### Review"] + _review_section(plan)
    out += ["", "### Running CI",
            f"CI does not run on `{branch}` by itself (an agent's code never runs on the self-hosted runners "
            f"unread). Once you have read it: **Actions → tests → Run workflow**, branch `{branch}`."]
    if head_now != fix["commit_sha"]:
        out += ["", f"**The base has moved on:** `{fix['branch']}` is at `{head_now[:7]}`; this fix was made and "
                    f"gated at `{fix['commit_sha'][:7]}`, and is not rebased (192). GitHub shows any conflict; "
                    "`/fix` on the issue makes a fresh attempt at the new head."]
    out += ["", "---", f"*Fix {fix['id']}, lease {fix['lease_id']}, patch `{plan['patch']['hash']}`. Built by the "
            "devulTest coordinator. Mark it ready for review and merge it to accept the fix, or close it to decline.*"]
    if closes and item.get("issue_number"):
        out += ["", f"Closes #{item['issue_number']}"]
    return "\n".join(out)


def _review_section(plan: dict) -> list[str]:
    """The review (194-197): its verdict, each concern as a box the developer ticks when it was right,
    what it checked, and its probe - collapsed - with the probe's runs over the fix and over the commit."""
    d, r = issues._safe, plan["review"]
    if r is None or r["state"] != "done":
        why = (r or {}).get("reason") or "none was run"
        return [f"_No review: {d(why)}._"]
    res = json.loads(r["result"])
    out = [f"**{res['verdict']}** by {r['profile']} ({r['model']}, {r['harness']}), {res.get('confidence')} confidence "
           f"- review {r['id']}", "", "> " + "\n> ".join(d(res["summary"]).splitlines())]
    if res.get("concerns"):
        out += ["", "**Concerns** - tick each one that turned out right; it is how reviewers are measured:"]
        for i, c in enumerate(res["concerns"]):
            where = f" `{d(c['path'])}" + (f":{c['line']}" if c.get("line") else "") + "`" if c.get("path") else ""
            ev = "; ".join(f"{e['kind']} {d(str(e['ref']))}" for e in c.get("evidence", []))
            out.append(f"- [ ] **{c['severity']}** {c['kind']}{where}: {d(c['what'])}"
                       + (f" _(evidence: {ev})_" if ev else "") + f" <!-- concern:{r['id']}:{i} -->")
    if res.get("checked"):
        out += ["", "**What it checked:** " + "; ".join(d(x) for x in res["checked"][:20])]
    if plan["probe_runs"]:
        out += ["", "**Its runs:**"] + [
            f"- request {q['id']}: {q['status']}, over {'the commit, without the fix' if q['kind'] == 'test-commit' else 'the fix'}"
            f", suites {', '.join(json.loads(q['suites'])) or 'all'}" + (f", run `{q['run']}`" if q["run"] else "")
            for q in plan["probe_runs"]]
    if plan["probe"]:
        diff = []
        for c in plan["probe"]:
            try:
                new = c.data.decode("utf-8") if c.data is not None else ""
            except UnicodeDecodeError:
                diff.append(f"{c.kind} {c.path}: binary")
                continue
            diff += [l.rstrip("\n") for l in difflib.unified_diff(
                plan["old"].get(c.path, "").splitlines(True), new.splitlines(True), f"a/{c.path}", f"b/{c.path}")]
        text = "\n".join(diff[:300]).replace("```", "``\u200b`")
        out += ["", "<details><summary>The probe the reviewer ran - never committed</summary>", "", "```diff", text,
                "```", "", "</details>"]
    return out


def _review_check(plan: dict) -> tuple[str, str]:
    r, d = plan["review"], issues._safe
    if r is None or r["state"] != "done":
        return "No review", f"No review: {d((r or {}).get('reason') or 'none was run')}. The PR opened without one (193)."
    res = json.loads(r["result"])
    worst = sorted({c["severity"] for c in res.get("concerns", [])}, key=["blocking", "major", "minor"].index)
    title = ("Approved" if res["verdict"] == "approve" else f"Concerns ({len(res.get('concerns', []))}"
             + (f", worst {worst[0]}" if worst else "") + ")") + f" by {r['model']}"
    return title, f"{d(res['summary'])}\n\nA review is a model's opinion and never blocks a merge (194); the PR's body has its concerns."


def _check_title(gate: dict) -> str:
    fixed = f"fixed {len(gate['fixed'])} of {len(gate['fixed']) + len(gate['still'])} key(s)"
    return f"Gate passed: {fixed}" + (" - other values moved" if gate.get("neutral") else ", nothing else moved")


def _check_summary(plan: dict) -> str:
    gate, d = plan["gate"], issues._safe
    out = [f"The coordinator's own run of this patch over every suite (`{gate['run']}`), against the CI run "
           f"that showed the item at the same commit (`{gate['reference']}`).", "", "**Fixed:**"]
    out += [f"- `{d(k)}`" for k in gate["fixed"][:40]]
    if gate.get("moves") or gate.get("gone"):
        out += ["", "**Also changed:**"] + [f"- `{d(m)}`" for m in ((gate.get("moves") or []) + (gate.get("gone") or []))[:40]]
    out += ["", "A gate is evidence about a patch, not a defence against one (170): read the diff."]
    return "\n".join(out)


# --- pieces -------------------------------------------------------------------------------------------

def _count(done: dict, result: dict) -> None:
    if result["state"] == "open":
        done["built"] += 1
    elif result["state"] == "refused":
        done["refused"] += 1
    elif result["state"] == "failed":
        done["errors"].append(f"fix PR for item {result['item']}: {result['reason']}")


def _checkout(settings: Settings, project):
    import io
    from . import runs
    with runs.GIT_LOCK:
        return runs.ensure_checkout(settings, project, io.StringIO())


def _old(settings: Settings, project, sha: str, path: str) -> str:
    import io
    from . import runs
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, io.StringIO())
        return runs._git(project, ["show", f"{sha}:{path}"], checkout, io.StringIO(), check=False)


def _clearing_run(settings: Settings, item_id: int) -> str | None:
    with store.connect(settings.database) as db:
        row = db.execute("""SELECT r.run FROM item_events e JOIN runs r ON r.id = e.run_id
                            WHERE e.item_id = ? AND e.kind = 'cleared' ORDER BY e.id DESC LIMIT 1""",
                         (item_id,)).fetchone()
    return row["run"] if row else None
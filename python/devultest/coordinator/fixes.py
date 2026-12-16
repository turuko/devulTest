"""Fix passes (4c step 3a, decisions 173-188): an agent changes the project so a triaged item no
longer fails or moves, and the coordinator's own run of its final patch - the gate - says whether it
did. When a fix starts: two models agreed on fix_code or fix_test, the developer's verdict says one,
or a judge asked with /fix (174). Who writes it: chosen by evidence, every eligible profile measured
before any is ranked (175, 185). What it may touch: the code or the suites, never both (176). Where
it works: the commit of the latest CI run on the coordinator's own machine that still shows the item,
which is also the gate's reference (184). Release 3a-1 ends at the gate's verdict; 3a-2 opens the PR."""
from __future__ import annotations

import io
import json
import sqlite3
import tomllib
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from .. import config
from ..errors import Refused
from . import agents, patch, runs, store, work
from .settings import Profile, Settings, SkillLimits

SKILL = "fix"
KINDS = patch.SCOPES                        # fix_code, fix_test - the recommendations a fix answers
AUTOMATIC = 2                               # fixes started without a judge's /fix, per item (174)
WARMUP = 5                                  # outcomes each eligible profile needs before any is ranked (175)
EXPLORE = 5                                 # after it, one fix in this many goes to the least-measured
HOLD = timedelta(minutes=10)                # in warm-up, a fix waits this long for a busy least-measured writer (200)
LIVE = ("writing", "gating")
SCORE = {"no_patch": 0.0, "failed": 0.0, "passed": 0.5}      # 3a-2 adds merged 1.0 and closed 0.0 (185)
CUT = ("could not start", "restarted", "credits ran out")    # a lease ended by what is not the writer's
VERDICTS = "('pass', 'fail', 'timeout', 'crash', 'setup')"


# --- what a fix is for, and where it works --------------------------------------------------------

def kind_for(db: sqlite3.Connection, item: sqlite3.Row, asked: bool) -> tuple[str | None, str]:
    """The fix an item wants, and why - or None and why not. The developer's latest verdict decides;
    without one, two models that agreed; a judge's /fix also takes a single triage. A disputed
    triage waits for the verdict (174)."""
    v = db.execute("SELECT recommendation, given_by FROM verdicts WHERE item_id = ? ORDER BY id DESC LIMIT 1",
                   (item["id"],)).fetchone()
    if v is not None:
        if v["recommendation"] in KINDS:
            return v["recommendation"], f"the verdict by {v['given_by']} says {v['recommendation']}"
        return None, f"the verdict says {v['recommendation']}, not a fix"
    if item["status"] == "disputed":
        return None, "the triage is disputed - a fix waits for the developer's verdict"
    first = db.execute("""SELECT result FROM results WHERE item_id = ? AND skill = 'triage' AND pass = 'first'
                          ORDER BY id DESC LIMIT 1""", (item["id"],)).fetchone()
    said = json.loads(first["result"]).get("recommendation") if first else None
    if said in KINDS and item["status"] == "agreed":
        return said, f"two models agreed on {said}"
    if said in KINDS and item["status"] == "triaged" and asked:
        return said, f"the triage says {said}"
    return None, f"the triage says {said}, not a fix" if said else "no triage or verdict asks for a fix"


def machine() -> str:
    """The coordinator's own machine, as its runs are named: the only one the gate can run on."""
    with config.machine_file_path().open("rb") as f:
        return str(tomllib.load(f).get("name", ""))


def default_branch(settings: Settings, project_name: str) -> str | None:
    project = settings.projects.get(project_name)
    if project is None:
        return None
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, io.StringIO())
        name = runs._git(project, ["rev-parse", "--abbrev-ref", "origin/HEAD"], checkout, io.StringIO(), check=False)
    return name.removeprefix("origin/") or None


def reference(db: sqlite3.Connection, settings: Settings, item: sqlite3.Row) -> sqlite3.Row | None:
    """The latest clean CI run on the coordinator's machine, on the item's line - its default branch
    if it was seen there, else its most recent - that still carries the item (184)."""
    here = machine()
    lines = db.execute("""SELECT ir.branch, max(r.started) AS latest FROM item_runs ir JOIN runs r ON r.id = ir.run_id
                          WHERE ir.item_id = ? AND ir.machine = ? GROUP BY ir.branch ORDER BY latest DESC""",
                       (item["id"], here)).fetchall()
    default = default_branch(settings, item["project"])
    for line in sorted(lines, key=lambda line: line["branch"] != default):
        latest = db.execute(
            f"""SELECT r.* FROM runs r JOIN suites s ON s.run_id = r.id AND s.name = ?
                WHERE r.project = ? AND r.branch IS ? AND r.machine = ? AND r.source = 'ci'
                  AND coalesce(r.dirty, 0) = 0 AND s.status IN {VERDICTS}
                ORDER BY r.started DESC, r.id DESC LIMIT 1""",
            (item["suite"], item["project"], line["branch"], here)).fetchone()
        if latest is not None and db.execute("SELECT 1 FROM item_runs WHERE item_id = ? AND run_id = ?",
                                             (item["id"], latest["id"])).fetchone():
            return latest
    return None


def _no_reference(item: sqlite3.Row) -> str:
    return (f"no clean CI run on {machine()} still shows item #{item['id']} - the gate runs only there, so this "
            "item gets no fix (184)")


# --- who writes it --------------------------------------------------------------------------------

def eligible(db: sqlite3.Connection, settings: Settings) -> tuple[list[Profile], list[str]]:
    """The profiles that may write a fix now, in config order - the primaries, or a primary's
    fallback while it is on it, whose harness passed the edit trial on this unit (179) - and why
    the others may not."""
    from . import trial
    out, why = [], []
    for profile in settings.profiles.values():
        if not profile.enabled or profile.fallback_for:
            continue
        if agents.get_state(db, f"fallback:{profile.name}") == "1":
            stand_in = next((f for f in settings.profiles.values() if f.fallback_for == profile.name and f.enabled), None)
            if stand_in is None:
                why.append(f"{profile.name} is on fallback and has none enabled")
                continue
            profile = stand_in
        ok, reason = trial.passed(settings, profile.harness)
        if ok:
            out.append(profile)
        else:
            why.append(f"{profile.name}: {reason}")
    return out, why


def records(db: sqlite3.Connection) -> dict[tuple[str, str, str], dict]:
    """Each writer's outcomes (185): per profile, model and harness, so a new model or harness under a
    profile's name starts at zero."""
    out: dict[tuple[str, str, str], dict] = {}
    for row in db.execute("""SELECT f.profile, f.model, f.harness, f.outcome, l.cost_usd FROM fixes f
                             LEFT JOIN leases l ON l.id = f.lease_id WHERE f.outcome IS NOT NULL"""):
        r = out.setdefault(_key(row["profile"], row["model"], row["harness"]), {"n": 0, "total": 0.0, "costs": []})
        r["n"] += 1
        r["total"] += row["outcome"]
        if row["cost_usd"] is not None:
            r["costs"].append(row["cost_usd"])
    for r in out.values():
        r["mean"] = r["total"] / r["n"]
        r["cost"] = sum(r["costs"]) / len(r["costs"]) if r["costs"] else None
    return out


def choose(db: sqlite3.Connection, settings: Settings, pinned: str | None = None,
           since: str | None = None) -> tuple[Profile | None, str]:
    """The writer for the next fix, and why it (175): while any eligible profile has fewer than
    WARMUP outcomes, the least-measured - waited for while it is busy, up to HOLD from `since`, when
    the fix fell due (200), then the least-measured with room; then the best record, cost breaking
    ties - and one fix in EXPLORE to the least-measured. The config's order only breaks ties.
    `pinned`: /fix <profile> - that one, if it may fix and has room."""
    candidates, why_not = eligible(db, settings)
    if pinned is not None:
        candidates = [p for p in candidates if p.name == pinned or p.fallback_for == pinned]
        if not candidates:
            return None, f"{pinned} may not fix now" + (f" ({'; '.join(why_not)})" if why_not else "")
    if not candidates:
        return None, "no profile may fix: " + ("; ".join(why_not) or "none enabled")
    room = [p for p in candidates if _running(db, p) < p.concurrent
            and not (p.auth == "api-key" and settings.fleet and agents.spent_today(db) >= settings.fleet.daily_usd)]
    if not room:
        return None, "every profile that may fix is busy or past today's spend"
    recs = records(db)
    order = {name: i for i, name in enumerate(settings.profiles)}
    n = lambda p: recs.get(_key(p.name, p.model, p.harness), {}).get("n", 0)
    least = min(room, key=lambda p: (n(p), order[p.name]))
    if pinned is not None:
        return room[0], f"asked for {pinned}"
    if min(n(p) for p in candidates) < WARMUP:
        fewest = min(candidates, key=lambda p: (n(p), order[p.name]))
        held = n(fewest) < n(least) and _running(db, fewest) >= fewest.concurrent    # busy, not capped
        if held and since and datetime.now(timezone.utc) - datetime.fromisoformat(since) < HOLD:
            return None, f"busy: warm-up waits for {fewest.name} ({n(fewest)} of {WARMUP} outcomes)"
        return least, f"warm-up: {least.name} has {n(least)} of {WARMUP} outcomes" + \
            (f" - {fewest.name} was busy for {int(HOLD.total_seconds() // 60)} minutes" if held else "")
    if sum(r["n"] for r in recs.values()) % EXPLORE == EXPLORE - 1:
        return least, f"one fix in {EXPLORE} to the least-measured: {least.name}, {n(least)} outcomes"
    rec = lambda p: recs[_key(p.name, p.model, p.harness)]
    best = min(room, key=lambda p: (-rec(p)["mean"], rec(p)["cost"] if rec(p)["cost"] is not None else 1e9,
                                    order[p.name]))
    return best, f"best record: {best.name}, {rec(best)['mean']:.2f} over {rec(best)['n']} fixes"


# --- when it starts -------------------------------------------------------------------------------

def want(db: sqlite3.Connection, settings: Settings, item_id: int, by: str, profile: str | None = None) -> str:
    """/fix [profile] or `fleet work fix`: a fix wanted now, started by the dispatcher within the
    fleet's limits. Checked here, so the judge hears at once why not."""
    item = work._get(db, item_id)
    if item["status"] not in work.FIXABLE:
        raise Refused(f"item #{item_id} is {item['status']} - a fix is for a triaged, agreed or disputed item")
    if _live(db, item_id) is not None:
        raise Refused(f"item #{item_id} has a fix under way")
    if item["fix_wanted"]:
        raise Refused(f"item #{item_id} already wants a fix ({json.loads(item['fix_wanted'])['by']}) - the "
                      "dispatcher starts it when a writer has room")
    kind, why = kind_for(db, item, asked=True)
    if kind is None:
        raise Refused(f"{why} - give a verdict with fix_code or fix_test first")
    if profile is not None and (profile not in settings.profiles or not settings.profiles[profile].enabled):
        raise Refused(f"no enabled profile called '{profile}'")
    if reference(db, settings, item) is None:
        raise Refused(_no_reference(item))
    now = store.now()
    db.execute("UPDATE items SET fix_wanted = ?, updated = ? WHERE id = ?",
               (json.dumps({"by": by, "profile": profile, "at": now}), now, item_id))
    said = f"{kind} ({why})" + (f" by {profile}" if profile else "")
    work._event(db, item_id, now, "fix wanted", by, detail=said)
    return said


def due(db: sqlite3.Connection, settings: Settings) -> list[tuple[int, str | None, str, bool, str | None]]:
    """Items a fix should start for now: (item, pinned profile, started by, automatic, since - when
    it fell due: the /fix, or the newest triage, verdict or run that asked for it). Wanted ones
    first; then those whose agreed triage or verdict asks for one - at most AUTOMATIC each, none
    while a fix of theirs passed the gate, and none again after a refusal until something new comes."""
    live = f"SELECT 1 FROM fixes f WHERE f.item_id = i.id AND f.state IN {LIVE}"
    statuses = ", ".join(f"'{s}'" for s in work.FIXABLE)
    out: list[tuple[int, str | None, str, bool, str | None]] = []
    for row in db.execute(f"""SELECT i.id, i.fix_wanted FROM items i WHERE i.fix_wanted IS NOT NULL
                              AND i.lease_holder IS NULL AND i.status IN ({statuses}) AND NOT EXISTS ({live})
                              ORDER BY i.id"""):
        asked = json.loads(row["fix_wanted"])
        out.append((row["id"], asked.get("profile"), asked.get("by") or "fix wanted", False, asked.get("at")))
    for item in db.execute(
            f"""SELECT i.*, max(coalesce((SELECT max(created) FROM verdicts WHERE item_id = i.id), ''),
                               coalesce((SELECT max(created) FROM results WHERE item_id = i.id), ''),
                               coalesce((SELECT max(attached) FROM item_runs WHERE item_id = i.id), '')) AS since
                FROM items i WHERE i.fix_wanted IS NULL AND i.lease_holder IS NULL
                AND i.status IN ('agreed', 'triaged', 'disputed') AND NOT EXISTS ({live})
                AND NOT EXISTS (SELECT 1 FROM fixes f WHERE f.item_id = i.id AND f.state = 'passed')
                AND (SELECT count(*) FROM fixes f WHERE f.item_id = i.id AND f.automatic = 1
                     AND f.state NOT IN ('refused', 'cut')) < {AUTOMATIC}
                AND NOT EXISTS (SELECT 1 FROM fixes f WHERE f.item_id = i.id AND f.state = 'refused'
                     AND f.created >= max(coalesce((SELECT max(created) FROM verdicts WHERE item_id = i.id), ''),
                                          coalesce((SELECT max(created) FROM results WHERE item_id = i.id), ''),
                                          coalesce((SELECT max(attached) FROM item_runs WHERE item_id = i.id), '')))
                ORDER BY i.id""").fetchall():
        if kind_for(db, item, asked=False)[0] is not None:
            out.append((item["id"], None, "dispatcher", True, item["since"] or None))
    return out


def start_due(settings: Settings) -> list[dict]:
    """The dispatcher's share (its caller has checked the drain and the day's cap): a fix for each
    item due, while a writer has room."""
    with store.connect(settings.database) as db:
        found = due(db, settings)
    started = []
    for item_id, pinned, by, automatic, since in found:
        with store.connect(settings.database) as db:
            profile, why = choose(db, settings, pinned, since)
        if profile is None:
            if "busy" in why:
                continue                      # waits for room, or for its writer (200) - a wanted fix stays wanted
            _refuse(settings, item_id, by, automatic, why)
            continue
        try:
            started.append(launch(settings, item_id, profile, by, automatic, why))
        except Refused as e:
            _refuse(settings, item_id, by, automatic, str(e))
    return started


def launch(settings: Settings, item_id: int, profile: Profile, started_by: str, automatic: bool,
           choice: str = "") -> dict:
    """A fix lease: its own limits (186), editing within its kind's scope (176), at the reference
    run's commit (184)."""
    from . import sandbox, trial
    limits = settings.skills.get(SKILL, SkillLimits())
    writer = replace(profile, budget_usd=limits.budget_usd or profile.budget_usd,
                     time_minutes=limits.time_minutes or profile.time_minutes,
                     max_turns=limits.max_turns or profile.max_turns)
    if settings.fleet is not None and settings.fleet.require_sandbox_check:
        for ok, why in (sandbox.passed(settings, writer.harness), sandbox.passed(settings, sandbox.RUN_KEY, sandbox.RUN),
                        trial.passed(settings, writer.harness)):
            if not ok:
                raise Refused(why)
    with store.connect(settings.database) as db:
        item = work._get(db, item_id)
        ref = reference(db, settings, item)
    if ref is not None and not runs.have_commit(settings, item["project"], ref["commit_sha"]):
        raise Refused(f"commit {ref['commit_sha'][:7]} of run {ref['run']} is not in the repository the coordinator fetches")
    with store.connect(settings.database) as db:
        if writer.auth == "api-key" and settings.fleet and agents.spent_today(db) >= settings.fleet.daily_usd:
            raise Refused(f"today's spend has reached the cap of ${settings.fleet.daily_usd:.2f}")
        item = work._get(db, item_id)
        kind, why = kind_for(db, item, asked=not automatic)
        if kind is None:
            raise Refused(why)
        if ref is None or reference(db, settings, item) is None:
            raise Refused(_no_reference(item))
        lease_id = store.inserted(db.execute(
            """INSERT INTO leases (project, item_id, profile, model, harness, auth, status, started, started_by, pass)
               VALUES (?, ?, ?, ?, ?, ?, 'starting', ?, ?, 'fix')""",
            (item["project"], item_id, writer.name, writer.model, writer.harness, writer.auth, store.now(), started_by)))
        name = f"lease-{lease_id}"
        token = store.add_token(db, name, ["read", "note", "work", "run"], item=item_id)
        db.execute("UPDATE leases SET token_name = ? WHERE id = ?", (name, lease_id))
        work.claim(db, item_id, name, writer.time_minutes + 10, fix=True)
        now = store.now()
        fix_id = store.inserted(db.execute(
            """INSERT INTO fixes (item_id, project, kind, why, started_by, automatic, lease_id, profile, model, harness,
                                  commit_sha, branch, reference_run, state, created, updated)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'writing', ?, ?)""",
            (item_id, item["project"], kind, why + (f"; {choice}" if choice else ""), started_by, int(automatic),
             lease_id, writer.name, writer.model, writer.harness, ref["commit_sha"], ref["branch"], ref["id"], now, now)))
        db.execute("UPDATE items SET fix_wanted = NULL WHERE id = ?", (item_id,))
        work._event(db, item_id, now, "fix", started_by,
                    detail=f"#{fix_id} {kind} by {writer.name} ({writer.model}) at {ref['commit_sha'][:7]} on "
                           f"{ref['branch'] or '-'}, against run {ref['run']} - {why}" + (f"; {choice}" if choice else ""))
        project = settings.projects[item["project"]]
        with runs.GIT_LOCK:
            checkout = runs.ensure_checkout(settings, project, io.StringIO())
        guarded, inside = patch.rules(project, checkout, ref["commit_sha"], kind)
        from . import reviews
        earlier = reviews.concerns_for(db, item_id)        
    tests = limits.test_runs or patch.TESTS_PER_LEASE
    may = (f"only {inside}/ - the tests" if inside else
           f"the project's code and data - never {guarded[-1]}/, the tests")
    brief = [f"- This is a fix pass, {kind}: {why}. Your working directory is the project at commit "
             f"{ref['commit_sha'][:7]} on {ref['branch'] or '-'}, where run {ref['run']} still shows the item - "
             "the run your patch is judged against.",
             f"- You may edit with your Edit and Write tools: {may}. Never the baselines, .github/, "
             "addons/devultest/ or devultest.toml. No shell, no web.",
             f"- test_patch runs your worktree in the coordinator's sandbox - {tests} runs this lease. What your "
             "worktree holds when you stop is your final patch: the coordinator runs it over the default set as the "
             "gate, and a developer reads every line."]
    if earlier:                                       # what reviews of earlier fixes on this item found (198)
        brief += ["- Earlier fixes of this item were reviewed. What the reviewers raised, and whether the developer "
                  "marked it right - weigh it, and say in your result how you answered it:"] + \
                 [f"  - {line}" for line in earlier[:20]]
    try:
        agents._prepare(settings, lease_id, item, writer, ref["commit_sha"], token, "fix", skill_name=SKILL,
                        scope=kind, brief=brief, test_runs=tests)
        agents._systemctl("start", "--no-block", agents.UNIT.format(lease_id))
        with store.connect(settings.database) as db:
            db.execute("UPDATE leases SET status = 'running' WHERE id = ?", (lease_id,))
    except Exception as e:
        agents.close(settings, lease_id, status="failed", reason=f"could not start: {type(e).__name__}: {e}")
        raise Refused(f"lease {lease_id} could not start: {e}") from e
    return {"lease": lease_id, "item": item_id, "pass": "fix", "fix": fix_id, "kind": kind,
            "profile": writer.name, "model": writer.model}


# --- the agent's result ---------------------------------------------------------------------------

def submit(db: sqlite3.Connection, item_id: int, holder: str, version: str, result: dict) -> dict:
    """A fix's result, already checked against its schema, from the lease writing it: kept with the
    fix; the item is let go. The patch is what the worktree holds when the lease ends, not this."""
    fix = db.execute("""SELECT f.*, l.id AS lease FROM fixes f JOIN leases l ON l.id = f.lease_id
                        WHERE f.item_id = ? AND f.state = 'writing' AND l.token_name = ?""",
                     (item_id, holder)).fetchone()
    if fix is None:
        raise Refused(f"no fix pass of yours on item #{item_id} - a fix result comes from the lease writing it")
    work._held_by(db, item_id, holder)
    mine = {r[0] for r in db.execute("SELECT id FROM requests WHERE lease_id = ?", (fix["lease"],))}
    foreign = [n for n in result.get("test_runs", []) if n not in mine]
    if foreign:
        raise Refused(f"/test_runs: {', '.join(map(str, foreign))} - not test_patch requests of this lease "
                      f"(its are: {', '.join(map(str, sorted(mine))) or 'none'})")
    now = store.now()
    db.execute("UPDATE fixes SET result = ?, skill_version = ?, updated = ? WHERE id = ?",
               (json.dumps(result, sort_keys=True), version, now, fix["id"]))
    work._event(db, item_id, now, "result", holder,
                detail=f"fix #{fix['id']}: {len(result.get('files', []))} file(s), {result.get('confidence')} confidence"
                + (f", {len(result['outside_scope'])} change(s) outside its scope" if result.get("outside_scope") else ""))
    work.release(db, item_id, holder, f"fix #{fix['id']} submitted")
    return {"fix": fix["id"], "item": item_id, "skill_version": version,
            "next": "your worktree as it is when you stop is the final patch; the coordinator gates it"}


# --- after the agent: the gate --------------------------------------------------------------------

def advance(settings: Settings) -> list[dict]:
    """Moves each live fix on: a writer's lease that ended → its final patch to the gate (or no patch,
    or cut short by what is not the writer's); a gate run that ended → its verdict."""
    done: list[dict] = []
    with store.connect(settings.database) as db:
        rows = db.execute("""SELECT f.*, l.status AS lease_status, l.reason AS lease_reason, q.status AS gate_status,
                                    q.run AS gate_run, q.reason AS gate_reason
                             FROM fixes f LEFT JOIN leases l ON l.id = f.lease_id
                             LEFT JOIN requests q ON q.id = f.request_id
                             WHERE f.state IN ('writing', 'gating') ORDER BY f.id""").fetchall()
    for fix in rows:
        with store.connect(settings.database) as db:
            if fix["state"] == "writing" and fix["lease_status"] not in agents.LIVE:
                done.append(_written(db, settings, fix))
            elif fix["state"] == "gating" and fix["gate_status"] not in ("queued", "running"):
                done.append(_gated(db, settings, fix))
    return [d for d in done if d]


def _written(db: sqlite3.Connection, settings: Settings, fix: sqlite3.Row) -> dict:
    reason = fix["lease_reason"] or ""
    if fix["lease_status"] == "stopped" or any(c in reason for c in CUT):
        return _end(db, fix, "cut", None, f"lease {fix['lease_id']} {fix['lease_status']}: {reason}")
    final = db.execute("SELECT id, hash, files FROM patches WHERE lease_id = ? AND kind = 'final' ORDER BY id DESC LIMIT 1",
                       (fix["lease_id"],)).fetchone()
    if final is None:
        why = reason if "final patch refused" in reason else (reason or "its worktree was unchanged")
        return _end(db, fix, "no_patch", SCORE["no_patch"], f"no patch from lease {fix['lease_id']}: {why}")
    return _gate(db, settings, fix, final)


def _gate(db: sqlite3.Connection, settings: Settings, fix: sqlite3.Row, final: sqlite3.Row) -> dict:
    """The coordinator's own run of the final patch over the default set (177) - the agent chooses
    nothing about it."""
    try:
        asked = runs.request(db, settings, fix["project"], fix["commit_sha"], [], [], f"fix-{fix['id']}",
                             patch_id=final["id"])
    except Refused:
        return {}                                  # the queue is full: the next pass asks again
    now = store.now()
    db.execute("UPDATE fixes SET state = 'gating', patch_id = ?, request_id = ?, updated = ? WHERE id = ?",
               (final["id"], asked["request"], now, fix["id"]))
    work._event(db, fix["item_id"], now, "gate", "coordinator",
                detail=f"fix #{fix['id']}: patch {final['hash']} ({final['files']} file(s)) over "
                       f"{fix['commit_sha'][:7]}, every suite - request #{asked['request']}")
    return {"fix": fix["id"], "state": "gating", "request": asked["request"]}


def _gated(db: sqlite3.Connection, settings: Settings, fix: sqlite3.Row) -> dict:
    if fix["gate_status"] == "interrupted":       # the coordinator restarted under it: run it again
        final = db.execute("SELECT id, hash, files FROM patches WHERE id = ?", (fix["patch_id"],)).fetchone()
        return _gate(db, settings, fix, final)
    if fix["gate_status"] == "refused":           # the commit, not the patch: the writer's record untouched
        return _end(db, fix, "cut", None, f"the gate run was refused: {fix['gate_reason']}")
    if fix["gate_status"] != "done":
        gate = {"passed": False, "reasons": [f"the gate run {fix['gate_status']}: {fix['gate_reason'] or ''}".strip()]}
        return _end(db, fix, "failed", SCORE["failed"], gate["reasons"][0], gate)
    gate = judge(db, fix)
    if gate["passed"]:
        return _end(db, fix, "passed", SCORE["passed"], None, gate)
    return _end(db, fix, "failed", SCORE["failed"], "; ".join(gate["reasons"]), gate)


def judge(db: sqlite3.Connection, fix: sqlite3.Row) -> dict:
    """The gate's verdict (177, 184): the patched run against the reference run at the same commit.
    It passes only if the item's own keys no longer fail or move, nothing fails or breaks that did
    not in the reference, and no check vanished. Other differences are listed, not judged."""
    item = work._get(db, fix["item_id"])
    gated = db.execute("SELECT * FROM runs WHERE project = ? AND run = ? ORDER BY id DESC LIMIT 1",
                       (fix["project"], fix["gate_run"])).fetchone()
    ref = db.execute("SELECT * FROM runs WHERE id = ?", (fix["reference_run"],)).fetchone()
    if gated is None or ref is None:
        return {"passed": False, "reasons": ["the gate run or its reference is not in the database"]}
    ran = {r["name"]: r["status"] for r in db.execute("SELECT name, status FROM suites WHERE run_id = ?", (gated["id"],))}
    after, before = work.raised_by(db, gated["id"]), work.raised_by(db, ref["id"])
    own = set(json.loads(item["keys"]))
    reasons: list[str] = []
    if item["suite"] not in ran:
        reasons.append(f"the gate did not run {item['suite']}")
    here = after.get(item["suite"], {})
    still = sorted(own & set(here.get("keys", [])))
    if here.get("kind") == "broken" and item["kind"] == "broken":
        still = sorted(set(still) | set(here["keys"]))
    blocking, moves, gone = [], [], []
    for suite, found in sorted(after.items()):
        new = set(found["keys"]) - set(before.get(suite, {}).get("keys", [])) - (own if suite == item["suite"] else set())
        for key in sorted(new):
            hard = found["kind"] == "broken" or key.startswith(("failing ", "vanished check "))
            (blocking if hard else moves).append(f"{suite}: {key}")
    for suite, found in sorted(before.items()):
        if suite in ran:
            left = set(found["keys"]) - set(after.get(suite, {}).get("keys", [])) - (own if suite == item["suite"] else set())
            gone += [f"{suite}: {key}" for key in sorted(left)]
    if still:
        reasons.append("still there: " + ", ".join(still[:10]))
    if blocking:
        reasons.append("newly failing, broken or vanished: " + ", ".join(blocking[:10]))
    passed = not reasons
    changed = {}
    if fix["patch_id"]:
        row = db.execute("SELECT summary FROM patches WHERE id = ?", (fix["patch_id"],)).fetchone()
        changed = json.loads(row["summary"]) if row else {}
    in_patch = {p for paths in changed.values() for p in paths}
    told = {f["path"] for f in json.loads(fix["result"]).get("files", [])} if fix["result"] else set()
    return {"passed": passed, "neutral": passed and bool(moves or gone), "reasons": reasons,
            "run": gated["run"], "reference": ref["run"], "fixed": sorted(own - set(still)), "still": still,
            "blocking": blocking, "moves": moves, "gone": gone, "files": changed,
            "unexplained": sorted(in_patch - told), "not_in_patch": sorted(told - in_patch)}


def _end(db: sqlite3.Connection, fix: sqlite3.Row, state: str, outcome: float | None, reason: str | None,
         gate: dict | None = None) -> dict:
    now = store.now()
    db.execute("UPDATE fixes SET state = ?, outcome = ?, reason = ?, gate = ?, updated = ? WHERE id = ?",
               (state, outcome, reason, json.dumps(gate) if gate is not None else None, now, fix["id"]))
    if gate is not None and "run" in gate:
        said = (f"fix #{fix['id']} {'PASSED' if gate['passed'] else 'FAILED'} in run {gate['run']} against "
                f"{gate['reference']}: fixed {len(gate['fixed'])} of {len(gate['fixed']) + len(gate['still'])} key(s)")
        if gate["reasons"]:
            said += " - " + "; ".join(gate["reasons"])
        if gate["moves"] or gate["gone"]:
            said += " - also changed: " + ", ".join((gate["moves"] + gate["gone"])[:8])
        if gate["unexplained"]:
            said += " - in the patch but not in the result: " + ", ".join(gate["unexplained"][:5])
    else:
        said = f"fix #{fix['id']} {state}" + (f": {reason}" if reason else "")
    work._event(db, fix["item_id"], now, "gate" if gate is not None else "fix ended", "coordinator", detail=said)
    return {"fix": fix["id"], "state": state, "outcome": outcome}


def _refuse(settings: Settings, item_id: int, by: str, automatic: bool, why: str) -> None:
    """A fix that could not start: said on the item - once, for an automatic one, until something new."""
    with store.connect(settings.database) as db:
        now = store.now()
        item = work._get(db, item_id)
        db.execute("""INSERT INTO fixes (item_id, project, kind, why, started_by, automatic, state, reason, created, updated)
                      VALUES (?, ?, '-', '-', ?, ?, 'refused', ?, ?, ?)""",
                   (item_id, item["project"], by, int(automatic), why, now, now))
        db.execute("UPDATE items SET fix_wanted = NULL WHERE id = ?", (item_id,))
        work._event(db, item_id, now, "fix refused", "coordinator", detail=why)


# --- pieces ---------------------------------------------------------------------------------------

def _live(db: sqlite3.Connection, item_id: int) -> sqlite3.Row | None:
    return db.execute(f"SELECT * FROM fixes WHERE item_id = ? AND state IN {LIVE}", (item_id,)).fetchone()


def _running(db: sqlite3.Connection, profile: Profile) -> int:
    return db.execute("SELECT count(*) FROM leases WHERE profile = ? AND status IN ('starting', 'running')",
                      (profile.name,)).fetchone()[0]


def _key(profile: str | None, model: str | None, harness: str | None) -> tuple[str, str, str]:
    """A writer, by the model as its profile names it - not its family's line, so a profile moved to
    another model id starts at zero (175)."""
    return (profile or "", (model or "").strip().lower(), harness or "")
"""The launcher (step 7): agents the coordinator starts for work items. Each runs in a lease - a
token bound to its item, a read-only worktree, a sandboxed unit as devul-agent with the network
only to localhost - and is recorded: profile, model, who paid, cost, outcome. Decisions 58, 62, 64,
75, 78."""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..errors import Refused
from . import events, harnesses, ledger, patch, runs, skills, store, untrusted, work
from .settings import Profile, Settings

UNIT = "devultest-agent@{}.service"
SYSTEMCTL = ["systemctl"]                 # the test replaces it
SWEEP = 300                               # seconds between passes when nothing happens (134)
LIVE = ("starting", "running")
COMPLETED = """EXISTS (SELECT 1 FROM runs r JOIN ci_completions c
                   ON r.ci_url LIKE '%/' || c.repo || '/actions/runs/' || c.run_id
                   WHERE r.id = (SELECT run_id FROM item_runs WHERE item_id = i.id
                                 ORDER BY attached DESC, run_id DESC LIMIT 1)
                     AND coalesce(c.conclusion, '') != 'cancelled')"""   # the item's latest run's CI run is done
                     

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def lease_root(settings: Settings) -> Path:
    return settings.database.parent / "leases"


# --- the fleet's switches ---------------------------------------------------------------------------

def get_state(db, key: str) -> str | None:
    row = db.execute("SELECT value FROM fleet_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row["value"]


def set_state(db, key: str, value: str | None) -> None:
    if value is None:
        db.execute("DELETE FROM fleet_state WHERE key = ?", (key,))
    else:
        db.execute("""INSERT INTO fleet_state (key, value, updated) VALUES (?, ?, ?)
                      ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated = excluded.updated""",
                   (key, value, store.now()))


def spent_today(db) -> float:
    midnight = _iso(_now().replace(hour=0, minute=0, second=0, microsecond=0))
    return db.execute("""SELECT coalesce(sum(cost_usd), 0) FROM leases
                         WHERE auth = 'api-key' AND started >= ?""", (midnight,)).fetchone()[0]


def answered(db, item_id: int) -> set[str]:
    """The models that have a result on the item, by canonical name - a check pass needs another (123)."""
    return {name for (model,) in db.execute("SELECT model FROM results WHERE item_id = ? AND model IS NOT NULL",
                                            (item_id,)) if (name := harnesses.canonical(model)) is not None}


def families(db, item_id: int) -> set[str]:
    """The families of the harnesses that have a result on the item."""
    return {f for (label,) in db.execute("SELECT harness FROM results WHERE item_id = ?", (item_id,))
            if (f := harnesses.family(label)) is not None}


def pick(db, settings: Settings, check_of: int | None = None) -> Profile | None:
    """In the config's order, the first enabled primary profile with room - or its fallback, once
    the primary has run out of credits (127); a primary out of credits with no fallback waits for
    `fleet resume` (217). For a check of an item, only a model that has not answered on it - and one
    of another family first, where one can (219)."""
    if check_of is not None:
        seen = families(db, check_of)
        other = _pick(db, settings, answered(db, check_of), lambda p: harnesses.get(p.harness).family not in seen)
        if other is not None:
            return other
    return _pick(db, settings, answered(db, check_of) if check_of is not None else set(), lambda p: True)


def _pick(db, settings: Settings, taken: set[str], wanted) -> Profile | None:
    for profile in settings.profiles.values():
        if not profile.enabled or profile.fallback_for:
            continue
        if get_state(db, f"fallback:{profile.name}") == "1":
            profile = next((f for f in settings.profiles.values() if f.fallback_for == profile.name and f.enabled),
                           None)
            if profile is None:
                continue
        if harnesses.canonical(profile.model) in taken or not wanted(profile):
            continue
        running = db.execute("SELECT count(*) FROM leases WHERE profile = ? AND status IN ('starting', 'running')",
                             (profile.name,)).fetchone()[0]
        if running < profile.concurrent:
            return profile
    return None


# --- dispatching ------------------------------------------------------------------------------------

class Dispatcher(threading.Thread):
    def __init__(self, settings: Settings):
        super().__init__(name="devultest-agents", daemon=True)
        self.settings = settings

    def run(self) -> None:
        try:
            with store.connect(self.settings.database) as db:      # a lease cut off by a restart
                cut_off = db.execute("SELECT id FROM leases WHERE status IN ('starting', 'running')").fetchall()
            for row in cut_off:
                if not _unit_active(row["id"]):
                    close(self.settings, row["id"], reason="the coordinator restarted while it ran")
        except Exception:                                          # never a reason to stop dispatching
            traceback.print_exc()
        waiter = events.BUS.subscribe("db", "lease")
        reported = 0                    # agents that said they ended, whose unit may still be stopping
        while True:
            try:
                tick(self.settings)
                with store.connect(self.settings.database) as db:
                    live = db.execute("SELECT count(*) FROM leases WHERE status IN ('starting', 'running')").fetchone()[0]
                reported = min(reported, live)
                timeout = min(SWEEP, next_due(self.settings) or SWEEP)
                if reported:
                    timeout = min(timeout, 1)
            except Exception:
                traceback.print_exc()
                timeout = 30
            came = waiter.wait(timeout)
            reported += sum(topic == "lease" for topic, _ in came)
            time.sleep(0.2)             # a burst of commits is one pass


def tick(settings: Settings) -> list[dict]:
    """One pass: close leases whose agent has ended and move fixes on to their gate, then start
    agents for settled, open items, the checks they want, and the fixes due."""
    from . import fixes, reviews                   # they use this module; asked here, once a pass
    finish_ended(settings)
    try:
        fixes.advance(settings)                    # gates run while drained too: they are the coordinator's
        reviews.advance(settings)
    except Exception:
        traceback.print_exc()
    with store.connect(settings.database) as db:
        work.expire_leases(db)
        if get_state(db, "drained") == "1" or spent_today(db) >= settings.fleet.daily_usd:
            return []
        settled = _iso(_now() - timedelta(minutes=settings.fleet.settle_minutes))
        day_ago = _iso(_now() - timedelta(days=1))
        items = [row["id"] for row in db.execute(          # settled: its CI run finished (136), or the backstop
            f"""SELECT i.id FROM items i WHERE i.status = 'open' AND i.lease_holder IS NULL
                 AND ((SELECT max(attached) FROM item_runs WHERE item_id = i.id) <= ? OR {COMPLETED})
                 AND (SELECT count(*) FROM leases l WHERE l.item_id = i.id AND l.status != 'done'
                      AND l.started >= ?) < 2
               ORDER BY i.id""", (settled, day_ago))]
        checks = [row["id"] for row in db.execute(           # second, blind passes (125) - after first ones
            """SELECT i.id FROM items i WHERE i.status = 'triaged' AND i.check_wanted IS NOT NULL
                 AND i.lease_holder IS NULL
                 AND (SELECT count(*) FROM leases l WHERE l.item_id = i.id AND l.status != 'done'
                      AND l.started >= ?) < 2
               ORDER BY i.id""", (day_ago,))]
    started = []
    for item in items:
        with store.connect(settings.database) as db:
            profile = pick(db, settings)
        if profile is None:
            break
        try:
            started.append(launch(settings, item, profile.name, "dispatcher"))
        except Refused:
            traceback.print_exc()
    for item in checks:
        with store.connect(settings.database) as db:
            profile = pick(db, settings, check_of=item)
        if profile is None:                    # each item has its own models to avoid
            continue
        try:
            started.append(launch(settings, item, profile.name, "dispatcher"))
        except Refused:
            traceback.print_exc()
    return started + fixes.start_due(settings) + reviews.start_due(settings)


def next_due(settings: Settings) -> float | None:
    """Seconds until something here falls due with no event to announce it: an open item's settle
    backstop, or an item's lease expiring. None when nothing is waiting on the clock."""
    if settings.fleet is None:
        return None
    settle = settings.fleet.settle_minutes
    with store.connect(settings.database) as db:
        dues = [row[0] for row in db.execute(
            """SELECT (SELECT max(attached) FROM item_runs WHERE item_id = i.id) FROM items i
               WHERE i.status = 'open' AND i.lease_holder IS NULL""") if row[0]]
        dues = [_iso(datetime.fromisoformat(d) + timedelta(minutes=settle)) for d in dues]
        dues += [row[0] for row in db.execute("SELECT lease_expires FROM items WHERE lease_expires IS NOT NULL")]
    future = [(datetime.fromisoformat(d) - _now()).total_seconds() for d in dues]
    future = [s for s in future if s > 0]
    return max(1.0, min(future) + 1) if future else None


# --- one lease --------------------------------------------------------------------------------------

def launch(settings: Settings, item_id: int, profile_name: str, started_by: str) -> dict:
    """An agent for an item: its first pass if the item is open, a check pass if it is triaged."""
    profile = settings.profiles.get(profile_name)
    if profile is None or not profile.enabled:
        raise Refused(f"no enabled profile called '{profile_name}'")
    if settings.fleet is not None and settings.fleet.require_sandbox_check:
        from . import sandbox                      # sandbox uses agents; asked here, as each agent starts
        ok, why = sandbox.passed(settings, profile.harness)
        if not ok:
            raise Refused(why)
    with store.connect(settings.database) as db:
        if profile.auth == "api-key" and spent_today(db) >= settings.fleet.daily_usd:
            raise Refused(f"today's spend has reached the cap of ${settings.fleet.daily_usd:.2f}")
        item = work._get(db, item_id)
        if item["status"] not in ("open", "triaged"):
            raise Refused(f"item #{item_id} is {item['status']} - an open item gets a first pass, a triaged one a check")
        which = "check" if item["status"] == "triaged" else "first"
        if which == "check" and harnesses.canonical(profile.model) in answered(db, item_id):
            raise Refused(f"{profile.model} has already answered on item #{item_id} - a check needs another model")
        latest = db.execute("""SELECT r.commit_sha FROM item_runs ir JOIN runs r ON r.id = ir.run_id
                               WHERE ir.item_id = ? ORDER BY r.started DESC, r.id DESC LIMIT 1""",
                            (item_id,)).fetchone()
        lease_id = store.inserted(db.execute(
            """INSERT INTO leases (project, item_id, profile, model, harness, auth, status, started, started_by, pass)
               VALUES (?, ?, ?, ?, ?, ?, 'starting', ?, ?, ?)""",
            (item["project"], item_id, profile.name, profile.model, profile.harness, profile.auth,
             store.now(), started_by, which)))
        name = f"lease-{lease_id}"
        token = store.add_token(db, name, ["read", "note", "work", "run"], item=item_id)
        db.execute("UPDATE leases SET token_name = ? WHERE id = ?", (name, lease_id))
        work.claim(db, item_id, name, profile.time_minutes + 10, check=which == "check")
    try:
        _prepare(settings, lease_id, item, profile, latest["commit_sha"] if latest else None, token, which)
        _systemctl("start", "--no-block", UNIT.format(lease_id))
        with store.connect(settings.database) as db:
            db.execute("UPDATE leases SET status = 'running' WHERE id = ?", (lease_id,))
    except Exception as e:
        close(settings, lease_id, status="failed", reason=f"could not start: {type(e).__name__}: {e}")
        raise Refused(f"lease {lease_id} could not start: {e}") from e
    return {"lease": lease_id, "item": item_id, "pass": which, "profile": profile.name, "model": profile.model}


def _prepare(settings: Settings, lease_id: int, item, profile: Profile, commit: str | None, token: str,
             which: str = "first", trial: str | None = None, skill_name: str = "triage",
             scope: str | None = None, brief: list[str] | None = None, test_runs: int | None = None, base_patch: int | None = None) -> None:
    """The lease's folder: the worktree, its private spec, MCP config and credentials, and the
    folders its harness writes. The worktree is the agent's to write through the group (its
    edits, if its work asks for them; its mounts guard the rest); its private folder is read-only to
    it. `trial`: the edit trial's prompt in place of a skill (168). A fix pass (`skill_name` fix)
    has a `scope` - what its edits may touch (176) - and a `brief` of its own in place of the
    lines about a triage. A review (195) begins from the fix's patch (base_patch), written into its worktree from the coordinator's own record of it."""
    project, fleet = settings.projects.get(item["project"]), settings.fleet
    if project is None or commit is None or fleet is None:
        raise Refused(f"no checkout, commit or [fleet] for item #{item['id']}")
    harness = harnesses.get(profile.harness)
    root = lease_root(settings) / str(lease_id)
    private, worktree = root / "private", root / "worktree"
    for folder in (root, private, *(root / f for f in harness.folders)):
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o2750 if folder == private else 0o2770)
    log = io.StringIO()
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, log)
        runs.fetch_if_stale(project, checkout, log)
        runs._git(project, ["worktree", "add", "--detach", str(worktree), commit], checkout, log)
    for carried in patch.STRIPPED:                  # nothing the repository carries may run
        path = worktree / carried
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    base = None
    if base_patch is not None:
        with store.connect(settings.database) as db:
            base = patch.load(db, base_patch)[1]
        patch.apply(worktree, base)

    untrusted.share_with_unit(worktree)
    guarded, inside = patch.rules(project, checkout, commit, scope, base)
    if inside is not None:                          # deny rules for all beside it; the patch check holds the rest
        guarded = list(dict.fromkeys(guarded + patch.outside(checkout, commit, inside)))

    skill = skills.load(settings, item["project"], skill_name) if trial is None else None
    edits = trial is not None or bool(skill and skill["edits"])
    with store.connect(settings.database) as db:
        db.execute("""UPDATE leases SET commit_sha = ?, edits = ?, scope = ?, test_runs = ?, base_patch_id = ?,
                      budget_usd = ? WHERE id = ?""",
                   (commit, int(edits), scope, test_runs, base_patch,
                    profile.budget_usd if profile.auth == "api-key" else None, lease_id))
    lines = [f"You are an agent started by the devulTest coordinator, lease {lease_id}, for work item #{item['id']}.",
             f"- The item is already claimed for you (holder lease-{lease_id}) for {profile.time_minutes} minutes; "
             "`heartbeat` if you need longer. Finish with `submit_result`; if you cannot, `release` it with the reason."]
    lines += brief if brief is not None else [
             f"- Your working directory is the project at commit {commit[:7]}, read-only. You have the coordinator's "
             "tools, and can read and search the files here."]
    lines.append(harness.tools(edits))
    lines.append("- Your model and harness are recorded by the coordinator.")
    if which == "check":
        lines.append("- You are an independent check: another agent has already triaged this item, and its result "
                     "and what was noted after it began are hidden from you until you submit. Triage it from the "
                     "evidence as if you were first - do not guess what it said.")
    if trial is not None:
        prompt = trial
    elif skill is not None:
        prompt = "\n\n".join(lines + [skills.render(skill, item["id"])])
    else:
        raise Refused("no skill and no trial to start a lease with")
    lease = harnesses.Lease(root, prompt, token, edits, tuple(guarded))
    mcp = {"mcpServers": {"devultest": {"type": "http", "url": f"{fleet.coordinator_url}/mcp",
                                        "headers": {"Authorization": f"Bearer {token}"}}}}
    _write(private / "mcp.json", json.dumps(mcp), 0o640)
    _write(private / "spec.json", json.dumps({"argv": harness.argv(fleet, profile, lease),
                                              "cwd": str(worktree), "timeout": profile.time_minutes * 60,
                                              "transcript": harness.transcript,
                                              "remove": list(harness.folders)}), 0o640)
    for name, text in harness.private_files(lease).items():
        _write(private / name, text, 0o640)
    for name, text in harness.lease_files(fleet, profile, lease).items():   # in its own folders: its to write
        _write(root / name, text, 0o660)
    env = harness.env(fleet, profile, lease)
    _write(private / "env", "".join(f"{k}={v}\n" for k, v in env.items()), 0o600)


def finish_ended(settings: Settings) -> list[int]:
    with store.connect(settings.database) as db:
        leases = db.execute("SELECT id, status, started FROM leases WHERE status IN ('starting', 'running')").fetchall()
    closed = []
    for lease in leases:
        young = datetime.fromisoformat(lease["started"]) > _now() - timedelta(seconds=60)
        if (lease["status"] == "starting" and young) or _unit_active(lease["id"]):
            continue
        close(settings, lease["id"])
        closed.append(lease["id"])
    return closed


def close(settings: Settings, lease_id: int, status: str | None = None, reason: str | None = None) -> dict:
    """Records how a lease ended and takes it apart: the token revoked, the item released if the
    agent did not finish it, the credentials and worktree removed, the transcript kept."""
    root = lease_root(settings) / str(lease_id)
    ended = untrusted.read_json(root / "exit.json", 1 << 16) or {}         # written in the unit: hostile input (166)
    stderr = untrusted.tail_text(root / "stderr.log", 2000)
    with store.connect(settings.database) as db:
        lease = db.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
        harness = harnesses.HARNESSES.get(lease["harness"])
        output = harness.output(root) if harness else {}           # read as hostile input, by its harness
        result = db.execute("SELECT id FROM results WHERE item_id = ? AND author = ? ORDER BY id DESC LIMIT 1",
                            (lease["item_id"], lease["token_name"])).fetchone()
        fixed = lease["pass"] in ("fix", "review") and db.execute(   # kept with its fix, or its review
            f"SELECT 1 FROM {'fixes' if lease['pass'] == 'fix' else 'reviews'} WHERE lease_id = ? AND result IS NOT NULL",
            (lease_id,)).fetchone() is not None
        if status is None and lease["pass"] == "trial":     # no result: the trial's own check judges it
            status = "done" if ended.get("exit") == 0 else ("timeout" if ended.get("timed_out") else "failed")
        if status is None:
            status = "done" if result or fixed else ("timeout" if ended.get("timed_out") else "failed")
        outcome = harnesses.get(lease["harness"]).outcome(output, stderr, lease["auth"])
        credits = status != "done" and outcome.out_of_credits
        if reason is None and status != "done":
            reason = outcome.said
        if credits:
            set_state(db, f"fallback:{lease['profile']}", "1")
            standin = any(p.fallback_for == lease["profile"] and p.enabled for p in settings.profiles.values())
            reason = (reason or "") + (" - the API credits ran out; the fallback profile takes over" if standin else
                                       f" - the API credits ran out; {lease['profile']} waits for "
                                       f"`fleet resume {lease['profile']}`")
        counted = ledger.spent(db, lease_id)             # the proxy's count; the harness's own kept beside it (211)
        db.execute("""UPDATE leases SET status = ?, ended = ?, exit = ?, seconds = ?, cost_usd = ?, reported_usd = ?,
                      result_id = ?, reason = ? WHERE id = ?""",
                   (status, store.now(), ended.get("exit"), ended.get("seconds"),
                    counted if counted is not None else outcome.cost_usd, outcome.cost_usd,
                    result["id"] if result else None, reason or None, lease_id))
        if lease["token_name"]:
            store.revoke_token(db, lease["token_name"])
        item = db.execute("SELECT lease_holder FROM items WHERE id = ?", (lease["item_id"],)).fetchone()
        if item and item["lease_holder"] == lease["token_name"]:
            work.release(db, lease["item_id"], lease["token_name"], f"lease {lease_id} ended: {status}")
        project = settings.projects.get(lease["project"])
    for path in (root / "private" / "env", root / "private" / "mcp.json"):
        if path.exists():
            path.unlink()
    if project is not None and lease["edits"] and lease["commit_sha"] and (root / "worktree").is_dir():
        _final_patch(settings, project, lease, root / "worktree")
    if project is not None and os.path.lexists(root / "worktree"):
        untrusted.remove_tree(root / "worktree")        # never git in it: the agent wrote its .git (165)
        with runs.GIT_LOCK:
            checkout = runs.ensure_checkout(settings, project, io.StringIO())
            runs._git(project, ["worktree", "prune"], checkout, io.StringIO(), check=False)
    for folder in harnesses.get(lease["harness"]).folders:     # agent_exec removes them; a fallback
        shutil.rmtree(root / folder, ignore_errors=True)
    return {"lease": lease_id, "status": status}


def _final_patch(settings: Settings, project, lease, worktree: Path) -> None:
    """What an editing lease left in its worktree, kept as its final patch - or why it was refused."""
    try:
        with runs.GIT_LOCK:
            checkout = runs.ensure_checkout(settings, project, io.StringIO())
        with store.connect(settings.database) as db:
            guarded, inside, base = patch.for_lease(db, project, checkout, lease)
        changes = patch.capture(checkout, lease["commit_sha"], worktree, guarded, inside, base)
        if changes:
            with store.connect(settings.database) as db:
                patch.save(db, lease["id"], lease["project"], lease["commit_sha"], "final", changes)
    except Refused as e:
        with store.connect(settings.database) as db:
            db.execute("UPDATE leases SET reason = trim(coalesce(reason, '') || ' - final patch refused: ' || ?, ' -') "
                       "WHERE id = ?", (str(e), lease["id"]))


def stop_all(settings: Settings) -> list[int]:
    with store.connect(settings.database) as db:
        ids = [row["id"] for row in db.execute("SELECT id FROM leases WHERE status IN ('starting', 'running')")]
    for lease_id in ids:
        _systemctl("stop", UNIT.format(lease_id), check=False)
        close(settings, lease_id, status="stopped", reason="stopped by fleet stop")
    return ids


def recent(db, limit: int) -> list:
    return db.execute("SELECT * FROM leases ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# --- pieces -----------------------------------------------------------------------------------------

def _unit_active(lease_id: int | str) -> bool:
    return _systemctl("is-active", "--quiet", UNIT.format(lease_id), check=False).returncode == 0


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(SYSTEMCTL + list(args), capture_output=True, text=True, timeout=60)
    if check and done.returncode != 0:
        raise RuntimeError(f"systemctl {' '.join(args)}: {done.stderr.strip() or done.returncode}")
    return done


def _write(path: Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)
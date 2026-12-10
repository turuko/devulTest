"""The launcher (step 7): agents the coordinator starts for work items. Each runs in a lease - a
token bound to its item, a read-only worktree, a sandboxed unit as devul-agent with the network
only to localhost - and is recorded: profile, model, who paid, cost, outcome. Decisions 58, 62, 64,
75, 78."""
from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ..errors import Refused
from . import runs, skills, store, work
from .settings import Profile, Settings

UNIT = "devultest-agent@{}.service"
SYSTEMCTL = ["systemctl"]                 # the test replaces it
TICK = 30                                 # seconds between the dispatcher's passes
DISALLOWED = ["Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch"]
CREDIT = re.compile(r"credit balance|insufficient (?:credit|funds)|billing", re.I)
LIVE = ("starting", "running")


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


def pick(db, settings: Settings, role: str) -> Profile | None:
    """The first enabled primary profile for the role with room - or its fallback, once the primary
    has run out of credits."""
    for profile in settings.profiles.values():
        if not profile.enabled or profile.fallback_for or role not in profile.roles:
            continue
        if get_state(db, f"fallback:{profile.name}") == "1":
            profile = next((f for f in settings.profiles.values() if f.fallback_for == profile.name and f.enabled),
                           None)
            if profile is None:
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
        with store.connect(self.settings.database) as db:      # a lease cut off by a restart
            for row in db.execute("SELECT id FROM leases WHERE status IN ('starting', 'running')").fetchall():
                if not _unit_active(row["id"]):
                    close(self.settings, row["id"], reason="the coordinator restarted while it ran")
        while True:
            try:
                tick(self.settings)
            except Exception:
                traceback.print_exc()
            time.sleep(TICK)


def tick(settings: Settings) -> list[dict]:
    """One pass: close leases whose agent has ended, then start agents for settled, open items."""
    finish_ended(settings)
    with store.connect(settings.database) as db:
        work.expire_leases(db)
        if get_state(db, "drained") == "1" or spent_today(db) >= settings.fleet.daily_usd:
            return []
        settled = _iso(_now() - timedelta(minutes=settings.fleet.settle_minutes))
        day_ago = _iso(_now() - timedelta(days=1))
        items = [row["id"] for row in db.execute(
            """SELECT i.id FROM items i WHERE i.status = 'open' AND i.lease_holder IS NULL
                 AND (SELECT max(attached) FROM item_runs WHERE item_id = i.id) <= ?
                 AND (SELECT count(*) FROM leases l WHERE l.item_id = i.id AND l.status != 'done'
                      AND l.started >= ?) < 2
               ORDER BY i.id""", (settled, day_ago))]
    started = []
    for item in items:
        with store.connect(settings.database) as db:
            profile = pick(db, settings, "triage")
        if profile is None:
            break
        try:
            started.append(launch(settings, item, profile.name, "dispatcher"))
        except Refused:
            traceback.print_exc()
    return started


# --- one lease --------------------------------------------------------------------------------------

def launch(settings: Settings, item_id: int, profile_name: str, started_by: str) -> dict:
    profile = settings.profiles.get(profile_name)
    if profile is None or not profile.enabled:
        raise Refused(f"no enabled profile called '{profile_name}'")
    with store.connect(settings.database) as db:
        if profile.auth == "api-key" and spent_today(db) >= settings.fleet.daily_usd:
            raise Refused(f"today's spend has reached the cap of ${settings.fleet.daily_usd:.2f}")
        item = work._get(db, item_id)
        if item["status"] != "open":
            raise Refused(f"item #{item_id} is {item['status']} - only an open item gets an agent")
        latest = db.execute("""SELECT r.commit_sha FROM item_runs ir JOIN runs r ON r.id = ir.run_id
                               WHERE ir.item_id = ? ORDER BY r.started DESC, r.id DESC LIMIT 1""",
                            (item_id,)).fetchone()
        lease_id = store.inserted(db.execute(
            """INSERT INTO leases (project, item_id, profile, model, harness, auth, status, started, started_by)
               VALUES (?, ?, ?, ?, ?, ?, 'starting', ?, ?)""",
            (item["project"], item_id, profile.name, profile.model, profile.harness, profile.auth,
             store.now(), started_by)))
        name = f"lease-{lease_id}"
        token = store.add_token(db, name, ["read", "note", "work", "run"], item=item_id)
        db.execute("UPDATE leases SET token_name = ? WHERE id = ?", (name, lease_id))
        work.claim(db, item_id, name, profile.time_minutes + 10)
    try:
        _prepare(settings, lease_id, item, profile, latest["commit_sha"] if latest else None, token)
        _systemctl("start", "--no-block", UNIT.format(lease_id))
        with store.connect(settings.database) as db:
            db.execute("UPDATE leases SET status = 'running' WHERE id = ?", (lease_id,))
    except Exception as e:
        close(settings, lease_id, status="failed", reason=f"could not start: {type(e).__name__}: {e}")
        raise Refused(f"lease {lease_id} could not start: {e}") from e
    return {"lease": lease_id, "item": item_id, "profile": profile.name, "model": profile.model}


def _prepare(settings: Settings, lease_id: int, item, profile: Profile, commit: str | None, token: str) -> None:
    """The lease's folder: the worktree it reads, its private spec, MCP config and credentials, and
    the directories its harness writes. Files the agent must read are group devul-agent; the
    credentials file is the service's alone (systemd reads it as root)."""
    project = settings.projects.get(item["project"])
    if project is None or commit is None:
        raise Refused(f"no checkout or commit for item #{item['id']}")
    root = lease_root(settings) / str(lease_id)
    private, worktree = root / "private", root / "worktree"
    for folder in (root, private, root / "claude", root / "home"):
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o2750 if folder == private else 0o2770)
    log = io.StringIO()
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, log)
        runs.fetch_if_stale(project, checkout, log)
        runs._git(project, ["worktree", "add", "--detach", str(worktree), commit], checkout, log)
    for carried in (".claude", ".mcp.json"):        # nothing the repository carries may run
        path = worktree / carried
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    skill = skills.load(settings, item["project"], "triage")
    prompt = "\n\n".join([
        f"You are an agent started by the devulTest coordinator, lease {lease_id}, for work item #{item['id']}.",
        f"- The item is already claimed for you (holder lease-{lease_id}) for {profile.time_minutes} minutes; "
        "`heartbeat` if you need longer. Finish with `submit_result`; if you cannot, `release` it with the reason.",
        f"- Your working directory is the project at commit {commit[:7]}, read-only. You have the coordinator's "
        "tools and can read files here - no shell, no edits, no web.",
        "- Your model and harness are recorded by the coordinator.",
        skills.render(skill, item["id"])])
    mcp = {"mcpServers": {"devultest": {"type": "http", "url": f"{settings.fleet.coordinator_url}/mcp",
                                        "headers": {"Authorization": f"Bearer {token}"}}}}
    _write(private / "mcp.json", json.dumps(mcp), 0o640)
    argv = [str(settings.fleet.claude)] + (["--bare"] if profile.auth == "api-key" else []) + [
        "-p", prompt, "--model", profile.model,
        "--mcp-config", str(private / "mcp.json"), "--strict-mcp-config",
        "--permission-mode", "dontAsk",
        "--allowedTools", "mcp__devultest__*",
        "--disallowedTools", *DISALLOWED,
        f"Read(//{str(private).lstrip('/')}/**)", f"Read(//{str(root / 'claude').lstrip('/')}/**)",
        "Read(//proc/**)", "Read(//etc/**)",
        "--max-turns", str(profile.max_turns), "--output-format", "json"]
    if profile.auth == "api-key":
        argv += ["--max-budget-usd", f"{profile.budget_usd:.2f}"]
    _write(private / "spec.json", json.dumps({"argv": argv, "cwd": str(worktree),
                                              "timeout": profile.time_minutes * 60}), 0o640)
    secret = (settings.fleet.api_key_file if profile.auth == "api-key" else settings.fleet.oauth_token_file)
    variable = "ANTHROPIC_API_KEY" if profile.auth == "api-key" else "CLAUDE_CODE_OAUTH_TOKEN"
    env = {variable: secret.read_text(encoding="utf-8").strip(),
           "HTTPS_PROXY": settings.fleet.proxy, "HTTP_PROXY": settings.fleet.proxy,
           "NO_PROXY": "127.0.0.1,localhost", "CLAUDE_CONFIG_DIR": str(root / "claude"),
           "HOME": str(root / "home"), "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}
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
    ended = _read_json(root / "exit.json") or {}
    output = _read_json(root / "output.json") or {}
    stderr = (root / "stderr.log").read_text(encoding="utf-8", errors="replace")[-2000:] if (root / "stderr.log").is_file() else ""
    said = f"{output.get('result') or ''} {stderr}"
    with store.connect(settings.database) as db:
        lease = db.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone()
        result = db.execute("SELECT id FROM results WHERE item_id = ? AND author = ? ORDER BY id DESC LIMIT 1",
                            (lease["item_id"], lease["token_name"])).fetchone()
        if status is None:
            status = "done" if result else ("timeout" if ended.get("timed_out") else "failed")
        credits = status != "done" and lease["auth"] == "api-key" and bool(CREDIT.search(said))
        if reason is None and status != "done":
            reason = (output.get("subtype") or "") + (": " + str(output.get("result"))[:300] if output.get("result")
                                                      else (": " + stderr.strip()[-300:] if stderr.strip() else ""))
        if credits:
            set_state(db, f"fallback:{lease['profile']}", "1")
            reason = (reason or "") + " - the API credits ran out; the fallback profile takes over"
        db.execute("""UPDATE leases SET status = ?, ended = ?, exit = ?, seconds = ?, cost_usd = ?, result_id = ?,
                      reason = ? WHERE id = ?""",
                   (status, store.now(), ended.get("exit"), ended.get("seconds"), output.get("total_cost_usd"),
                    result["id"] if result else None, reason or None, lease_id))
        if lease["token_name"]:
            store.revoke_token(db, lease["token_name"])
        item = db.execute("SELECT lease_holder FROM items WHERE id = ?", (lease["item_id"],)).fetchone()
        if item and item["lease_holder"] == lease["token_name"]:
            work.release(db, lease["item_id"], lease["token_name"], f"lease {lease_id} ended: {status}")
        project = settings.projects.get(lease["project"])
    for transcript in sorted((root / "claude").glob("projects/**/*.jsonl")):
        shutil.copyfile(transcript, root / "transcript.jsonl")
    for path in (root / "private" / "env", root / "private" / "mcp.json"):
        if path.exists():
            path.unlink()
    if project is not None and (root / "worktree").exists():
        with runs.GIT_LOCK:
            checkout = runs.ensure_checkout(settings, project, io.StringIO())
            runs._git(project, ["worktree", "remove", "--force", str(root / "worktree")], checkout, io.StringIO(),
                      check=False)
            runs._git(project, ["worktree", "prune"], checkout, io.StringIO(), check=False)
    for folder in (root / "claude", root / "home"):
        shutil.rmtree(folder, ignore_errors=True)
    return {"lease": lease_id, "status": status}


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

def _unit_active(lease_id: int) -> bool:
    return _systemctl("is-active", "--quiet", UNIT.format(lease_id), check=False).returncode == 0


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    done = subprocess.run(SYSTEMCTL + list(args), capture_output=True, text=True, timeout=60)
    if check and done.returncode != 0:
        raise RuntimeError(f"systemctl {' '.join(args)}: {done.stderr.strip() or done.returncode}")
    return done


def _write(path: Path, text: str, mode: int) -> None:
    path.write_text(text, encoding="utf-8")
    os.chmod(path, mode)


def _read_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    except (OSError, ValueError):
        return None
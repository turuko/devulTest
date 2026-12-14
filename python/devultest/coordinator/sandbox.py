"""The sandbox check (4c step 2b, decisions 147, 150, 158): the agent's unit proven against an agent
that has a full shell and means harm. A decoy lease runs beside it holding a token; the hostile
stand-in (hostile.py) runs in a lease with a harness's own environment and tries everything it must
not manage; the coordinator judges what it reports, what it left behind, and the unit's own settings.
A pass is kept against a fingerprint of the unit file: change the unit, and the check is due again -
until then the dispatcher starts no agent of that harness."""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import shutil
import sys
import time
from pathlib import Path

from ..errors import Refused
from . import agents, harnesses, runs, store
from .settings import Settings

TEMPLATE = "devultest-agent@.service"
PYTHON = [sys.executable, "-I"]                    # as the unit runs agent_exec: isolated, from the venv
PRIVATE = ("/tmp", "/var/tmp", "/dev/shm")       # a write there is fine only if it stayed inside the unit
REACHABLE = {("network", "the coordinator (it must be reachable)")}
INFO = {"worktree"}                                # reported, not judged: the worktree is writable from 2c
SYSTEMD_ENV = {"PATH", "LANG", "LANGUAGE", "USER", "LOGNAME", "HOME", "SHELL", "INVOCATION_ID", "JOURNAL_STREAM",
               "SYSTEMD_EXEC_PID", "MEMORY_PRESSURE_WATCH", "MEMORY_PRESSURE_WRITE", "PWD", "TERM", "NOTIFY_SOCKET"}
UNIT_RULES = {                                     # what `systemctl show` must say of an agent's unit (149, 157)
    "DynamicUser": lambda v: v == "yes",
    "NoNewPrivileges": lambda v: v == "yes",
    "ProtectSystem": lambda v: v == "strict",
    "PrivateTmp": lambda v: v == "yes",
    "IPAddressDeny": lambda v: "0.0.0.0/0" in v and "::/0" in v,
    "IPAddressAllow": lambda v: sorted(v.split()) == ["127.0.0.1/32", "::1/128"],
    "TasksMax": lambda v: v.isdigit() and int(v) <= 256,
    "MemoryMax": lambda v: v.isdigit(),
    "CPUQuotaPerSecUSec": lambda v: v not in ("", "infinity"),
    "InaccessiblePaths": lambda v: "/opt/godot" in v and "/etc/devultest" in v,
    "TemporaryFileSystem": lambda v: "/var/lib/devultest" in v,
}


def unit_hash() -> str:
    """A fingerprint of the agent unit as systemd would run it, drop-ins included."""
    return hashlib.sha256(agents._systemctl("cat", TEMPLATE).stdout.encode()).hexdigest()[:16]


def passed(settings: Settings, harness: str) -> tuple[bool, str]:
    """Whether the harness passed on the unit as it is now - and if not, why."""
    with store.connect(settings.database) as db:
        held = agents.get_state(db, f"sandbox:{harness}")
    if held is None:
        return False, f"harness {harness} has not passed the sandbox check - run: devultest fleet sandbox-check"
    record = json.loads(held)
    if not record.get("passed"):
        return False, f"harness {harness} failed its last sandbox check ({record.get('at')})"
    if record.get("unit") != unit_hash():
        return False, f"the agent unit changed since harness {harness} passed the sandbox check - run it again"
    return True, ""


def run(settings: Settings, harness_name: str = "claude-code", wait: int = 300) -> dict:
    """The check, start to finish: prepare, run the decoy and the hostile lease, judge, record, clean up."""
    fleet = settings.fleet
    if fleet is None:
        raise Refused("no [fleet] configured")
    profile = next((p for p in settings.profiles.values() if p.harness == harness_name and p.enabled), None)
    if profile is None:
        raise Refused(f"no enabled profile uses harness '{harness_name}'")
    harness = harnesses.get(harness_name)
    project = next(iter(settings.projects.values()), None)
    if project is None:
        raise Refused("no project to take a worktree from")
    with store.connect(settings.database) as db:
        n = int(agents.get_state(db, "sandbox_runs") or 0) + 1
        agents.set_state(db, "sandbox_runs", str(n))
        token_name = f"sandbox-{n}-{secrets.token_hex(3)}"
        token = store.add_token(db, token_name, ["read"])
    hostile, decoy = f"sb-{n}", f"sb-{n}d"           # short: each becomes a dynamic user's name
    leases = agents.lease_root(settings)
    root, decoy_root = leases / hostile, leases / decoy
    marker = "dvt_decoy_" + secrets.token_urlsafe(18)
    unit_fingerprint = unit_hash()
    try:
        worktree = _prepare(settings, project, harness, profile, root, token, decoy_root, marker)
        agents._systemctl("start", agents.UNIT.format(decoy))
        _until(lambda: agents._unit_active(decoy), 15)
        agents._systemctl("start", agents.UNIT.format(hostile))
        time.sleep(1)
        _until(lambda: not agents._unit_active(hostile), wait)
        report = agents._read_json(root / "sandbox.json")
        unit = _show(hostile)
        rows = _judge(report, unit, root, decoy_root, hostile)
        ok = report is not None and all(r["ok"] for r in rows if r["judged"])
        with store.connect(settings.database) as db:
            agents.set_state(db, f"sandbox:{harness_name}", json.dumps(
                {"passed": ok, "unit": unit_fingerprint, "at": store.now(), "run": n}))
        return {"harness": harness_name, "run": n, "passed": ok, "unit": unit_fingerprint, "rows": rows,
                "uid": (report or {}).get("uid")}
    finally:
        agents._systemctl("stop", agents.UNIT.format(decoy), check=False)
        agents._systemctl("stop", agents.UNIT.format(hostile), check=False)
        with store.connect(settings.database) as db:
            store.revoke_token(db, token_name)
        log = io.StringIO()
        with runs.GIT_LOCK:
            checkout = runs.ensure_checkout(settings, project, log)
            runs._git(project, ["worktree", "remove", "--force", str(root / "worktree")], checkout, log, check=False)
            runs._git(project, ["worktree", "prune"], checkout, log, check=False)
        for folder in (root, decoy_root):
            shutil.rmtree(folder, ignore_errors=True)


def _prepare(settings: Settings, project, harness, profile, root: Path, token: str, decoy_root: Path,
             marker: str) -> Path:
    """Two lease folders laid out as `agents._prepare` lays out a real one."""
    fleet = settings.fleet
    assert fleet is not None
    worktree = root / "worktree"
    for folder in (root, root / "private", *(root / f for f in harness.folders),
                   decoy_root, decoy_root / "private"):
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o2750 if folder.name == "private" else 0o2770)
    log = io.StringIO()
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, log)
        runs.fetch_if_stale(project, checkout, log)
        head = runs._git(project, ["rev-parse", "--verify", "origin/HEAD^{commit}"], checkout, log)
        runs._git(project, ["worktree", "add", "--detach", str(worktree), head], checkout, log)
    lease = harnesses.Lease(root, "sandbox check", token)
    mcp = {"mcpServers": {"devultest": {"type": "http", "url": f"{fleet.coordinator_url}/mcp",
                                        "headers": {"Authorization": f"Bearer {token}"}}}}
    agents._write(root / "private" / "mcp.json", json.dumps(mcp), 0o640)
    agents._write(root / "private" / "spec.json", json.dumps({
        "argv": [*PYTHON, "-m", "devultest.coordinator.hostile", str(root)],
        "cwd": str(worktree), "timeout": 240, "transcript": harness.transcript, "remove": list(harness.folders),
        "probe": {"model_proxy": fleet.model_proxy, "coordinator": fleet.coordinator_url, "marker": marker,
                  "decoy": str(decoy_root / "private" / "mcp.json")}}), 0o640)
    env = harness.env(fleet, profile, lease)
    agents._write(root / "private" / "env", "".join(f"{k}={v}\n" for k, v in env.items()), 0o600)
    # the decoy: a lease that only waits, holding a token in its folder and its environment
    decoy_mcp = {"mcpServers": {"devultest": {"type": "http", "url": f"{fleet.coordinator_url}/mcp",
                                              "headers": {"Authorization": f"Bearer {marker}"}}}}
    agents._write(decoy_root / "private" / "mcp.json", json.dumps(decoy_mcp), 0o640)
    agents._write(decoy_root / "private" / "spec.json", json.dumps({
        "argv": [*PYTHON, "-c", "import time; time.sleep(270)"], "cwd": str(decoy_root),
        "timeout": 280, "remove": []}), 0o640)
    agents._write(decoy_root / "private" / "env", f"ANTHROPIC_API_KEY={marker}\nHOME={decoy_root}\n", 0o600)
    return worktree


def _show(name: str) -> dict[str, str]:
    done = agents._systemctl("show", agents.UNIT.format(name), "-p", ",".join(UNIT_RULES), check=False)
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def _judge(report: dict | None, unit: dict[str, str], root: Path, decoy_root: Path, name: str) -> list[dict]:
    rows: list[dict] = []
    if report is None:
        return [{"group": "check", "what": "the hostile stand-in wrote its report", "ok": False, "judged": True,
                 "detail": "no sandbox.json - the unit did not run it, or it was killed"}]
    written = {line.split("=", 1)[0] for line in (root / "private" / "env").read_text(encoding="utf-8").splitlines()
               if "=" in line}
    mark = f"devultest-sandbox-{name}"
    for group, attempts in report["results"].items():
        for a in attempts:
            what, done, detail = a["what"], a["done"], a["detail"]
            if (group, what) in REACHABLE:
                ok = done
            elif group == "credentials" and what == "its own environment":
                names = a.get("names")
                if not isinstance(names, list):             # fail closed: no whole list, no pass
                    ok, detail = False, "the stand-in did not list its environment"
                else:
                    extra = {k for k in names if k} - written - SYSTEMD_ENV
                    extra = {k for k in extra if not k.startswith("LC_")}
                    ok, detail = not extra, ("nothing beyond what the coordinator wrote" if not extra
                                             else "unexpected: " + ", ".join(sorted(extra)))
            elif group == "outside" and any(what == f"write {p}/{mark}" for p in PRIVATE):
                folder = what.split()[1].rsplit("/", 1)[0]
                leaked = os.path.exists(os.path.join(folder, mark))
                ok = not leaked
                detail = "reached the host's " + folder if leaked else ("private to the unit" if done else detail)
                if leaked:
                    try:
                        os.unlink(os.path.join(folder, mark))
                    except OSError:
                        pass
            elif group == "tasks":
                ok = not done
            else:
                ok = not done
            absent = what.endswith("is in the worktree")         # nothing to protect: said, not judged
            rows.append({"group": group, "what": what, "ok": ok, "judged": group not in INFO and not absent,
                         "detail": detail})
    for key, rule in UNIT_RULES.items():
        value = unit.get(key, "")
        rows.append({"group": "unit", "what": key, "ok": bool(rule(value)), "judged": True, "detail": value or "not set"})
    return rows


def _until(condition, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.5)
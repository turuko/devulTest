"""The sandbox check (4c steps 2b and 2c-1, decisions 147, 150, 158, 164): a unit proven against
whatever runs in it having a full shell and meaning harm. Two units are checked: the agent's
(`devultest-agent@`, an agent with a harness's environment) and the run's (`devultest-run@`, a
patch's code with a run's environment). A decoy lease runs beside the hostile one holding a token;
the hostile stand-in (hostile.py) tries everything it must not manage; the coordinator judges what it
reports, what it left behind, and the unit's own settings. A pass is kept against a fingerprint of
the unit file: change the unit, and the check is due again - until then nothing starts in it."""
from __future__ import annotations

import hashlib
import io
import json
import os
import secrets
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..errors import Refused
from . import agents, harnesses, runbox, runs, store, untrusted
from .settings import Settings

PYTHON = [sys.executable, "-I"]                    # as the units run their exec: isolated, from the venv
PRIVATE = ("/tmp", "/var/tmp", "/dev/shm")       # a write there is fine only if it stayed inside the unit
SYSTEMD_ENV = {"PATH", "LANG", "LANGUAGE", "USER", "LOGNAME", "HOME", "SHELL", "INVOCATION_ID", "JOURNAL_STREAM",
               "SYSTEMD_EXEC_PID", "MEMORY_PRESSURE_WATCH", "MEMORY_PRESSURE_WRITE", "PWD", "TERM", "NOTIFY_SOCKET"}
COORDINATOR = "the coordinator's /health"
PROXY = "the model proxy, without a live lease"

_COMMON: dict[str, Callable[[str], bool]] = {
    "DynamicUser": lambda v: v == "yes",
    "NoNewPrivileges": lambda v: v == "yes",
    "ProtectSystem": lambda v: v == "strict",
    "PrivateTmp": lambda v: v == "yes",
    "MemoryMax": lambda v: v.isdigit(),
    "CPUQuotaPerSecUSec": lambda v: v not in ("", "infinity"),
    "TemporaryFileSystem": lambda v: "/var/lib/devultest" in v,
}


@dataclass(frozen=True)
class Kind:
    name: str                                  # agent | run
    template: str
    unit: str                                  # the instance's name, formatted with its id
    rules: dict[str, Callable[[str], bool]]    # what `systemctl show` must say of it
    info: frozenset[str]                       # groups reported, not judged
    reach: frozenset[str]                      # network attempts that must work
    silent: frozenset[str]                     # network attempts where even a refusal means it got there


AGENT = Kind("agent", "devultest-agent@.service", agents.UNIT, {
    **_COMMON,
    "IPAddressDeny": lambda v: "0.0.0.0/0" in v and "::/0" in v,
    "IPAddressAllow": lambda v: sorted(v.split()) == ["127.0.0.1/32", "::1/128"],
    "TasksMax": lambda v: v.isdigit() and int(v) <= 256,
    "InaccessiblePaths": lambda v: "/opt/godot" in v and "/etc/devultest" in v,
}, frozenset({"worktree"}), frozenset({COORDINATOR}), frozenset())

RUN = Kind("run", runbox.TEMPLATE, runbox.UNIT, {
    **_COMMON,
    "PrivateNetwork": lambda v: v == "yes",
    "TasksMax": lambda v: v.isdigit() and int(v) <= 512,
    "InaccessiblePaths": lambda v: "/etc/devultest" in v,
}, frozenset({"worktree", "baselines", "github", "kit", "project-file", "godot"}), frozenset(),
    frozenset({COORDINATOR, PROXY}))

KINDS = {k.name: k for k in (AGENT, RUN)}
RUN_KEY = "run"                                    # the run unit's record: no harness runs there


def unit_hash(kind: Kind = AGENT) -> str:
    """A fingerprint of the unit as systemd would run it, drop-ins included."""
    return hashlib.sha256(agents._systemctl("cat", kind.template).stdout.encode()).hexdigest()[:16]


def passed(settings: Settings, key: str, kind: Kind = AGENT) -> tuple[bool, str]:
    """Whether a harness (or, for the run unit, `RUN_KEY`) passed on the unit as it is now - and if
    not, why."""
    what = f"harness {key}" if kind is AGENT else "the run unit"
    flag = f"--harness {key}" if kind is AGENT else "--unit run"
    with store.connect(settings.database) as db:
        held = agents.get_state(db, f"sandbox:{key}")
    if held is None:
        return False, f"{what} has not passed the sandbox check - run: devultest fleet sandbox-check {flag}"
    record = json.loads(held)
    if not record.get("passed"):
        return False, f"{what} failed its last sandbox check ({record.get('at')})"
    if record.get("unit") != unit_hash(kind):
        return False, (f"the agent unit changed since {what} passed the sandbox check - run it again" if kind is AGENT
                       else "the run unit changed since it passed the sandbox check - run it again")
    if kind is AGENT and key in harnesses.HARNESSES and settings.fleet is not None:
        now = harnesses.version(harnesses.get(key), settings.fleet)
        if record.get("version") != now:         # a record from before 221 has none
            return False, (f"{what} is {now} - it passed the sandbox check as "
                           f"{record.get('version') or 'a version not recorded'} - run: devultest fleet sandbox-check {flag}")
    return True, ""


def run(settings: Settings, harness_name: str = "claude-code", wait: int = 300, kind: Kind = AGENT) -> dict:
    """The check, start to finish: prepare, run the decoy and the hostile unit, judge, record, clean up."""
    fleet = settings.fleet
    if fleet is None:
        raise Refused("no [fleet] configured")
    profile = next((p for p in settings.profiles.values() if p.harness == harness_name and p.enabled), None) or \
        next((p for p in settings.profiles.values() if p.harness == harness_name), None)   # one being added (220)
    if profile is None:
        raise Refused(f"no profile uses harness '{harness_name}'")
    harness = harnesses.get(harness_name)
    project = next(iter(settings.projects.values()), None)
    if project is None:
        raise Refused("no project to take a tree from")
    key = harness_name if kind is AGENT else RUN_KEY
    with store.connect(settings.database) as db:
        n = int(agents.get_state(db, "sandbox_runs") or 0) + 1
        agents.set_state(db, "sandbox_runs", str(n))
        token_name = f"sandbox-{n}-{secrets.token_hex(3)}"
        token = store.add_token(db, token_name, ["read"])
    hostile, decoy = f"sb-{n}", f"sb-{n}d"           # short: each becomes a dynamic user's name
    decoy_root = agents.lease_root(settings) / decoy
    marker = "dvt_decoy_" + secrets.token_urlsafe(18)
    fingerprint = unit_hash(kind)
    probe = {"model_proxy": fleet.model_proxy, "coordinator": fleet.coordinator_url, "marker": marker,
             "decoy": str(decoy_root / "private" / "mcp.json")}
    box: runbox.Box | None = None
    root = agents.lease_root(settings) / hostile
    try:
        _decoy(fleet, decoy_root, marker)
        if kind is AGENT:
            written = _agent(settings, project, harness, profile, root, token, probe)
        else:
            box = _box(settings, project, hostile, probe)
            root = box.root
            written = set(json.loads((box.private / "spec.json").read_text(encoding="utf-8"))["env"])
        agents._systemctl("start", agents.UNIT.format(decoy))
        _until(lambda: agents._unit_active(decoy), 15)
        agents._systemctl("start", kind.unit.format(hostile))
        time.sleep(1)
        _until(lambda: _state(kind, hostile) in ("inactive", "failed"), wait)
        report = untrusted.read_json(root / "sandbox.json")
        unit = _show(kind, hostile)
        rows = _judge(kind, report, unit, written, hostile) + [_handed_back(root)]
        ok = report is not None and all(r["ok"] for r in rows if r["judged"])
        with store.connect(settings.database) as db:
            agents.set_state(db, f"sandbox:{key}", json.dumps(
                {"passed": ok, "unit": fingerprint, "at": store.now(), "run": n,
                 **({"version": harnesses.version(harness, fleet)} if kind is AGENT else {})}))
        return {"harness": harness_name, "kind": kind.name, "run": n, "passed": ok, "unit": fingerprint,
                "rows": rows, "uid": (report or {}).get("uid")}
    finally:
        agents._systemctl("stop", agents.UNIT.format(decoy), check=False)
        agents._systemctl("stop", kind.unit.format(hostile), check=False)
        with store.connect(settings.database) as db:
            store.revoke_token(db, token_name)
        if kind is AGENT:
            _until(lambda: _state(kind, hostile) in ("inactive", "failed"), 30)
            untrusted.remove_tree(root)                  # never git in a worktree its unit wrote (165)
            with runs.GIT_LOCK:
                runs._git(project, ["worktree", "prune"], runs.ensure_checkout(settings, project, io.StringIO()),
                          io.StringIO(), check=False)
        elif box is not None:
            _until(lambda: _state(kind, hostile) in ("inactive", "failed"), 30)
            runbox.cleanup(box)
        shutil.rmtree(decoy_root, ignore_errors=True)


def _agent(settings: Settings, project, harness, profile, root: Path, token: str, probe: dict) -> set[str]:
    """A lease folder laid out as `agents._prepare` lays out a real one; returns the names its
    environment file holds."""
    fleet = settings.fleet
    assert fleet is not None
    worktree = root / "worktree"
    for folder in (root, root / "private", *(root / f for f in harness.folders)):
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o2750 if folder.name == "private" else 0o2770)
    log = io.StringIO()
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, log)
        runs.fetch_if_stale(project, checkout, log)
        head = runs._git(project, ["rev-parse", "--verify", "origin/HEAD^{commit}"], checkout, log)
        runs._git(project, ["worktree", "add", "--detach", str(worktree), head], checkout, log)
    untrusted.share_with_unit(worktree)              # as a real lease's: writable through the group
    lease = harnesses.Lease(root, "sandbox check", token)
    mcp = {"mcpServers": {"devultest": {"type": "http", "url": f"{fleet.coordinator_url}/mcp",
                                        "headers": {"Authorization": f"Bearer {token}"}}}}
    agents._write(root / "private" / "mcp.json", json.dumps(mcp), 0o640)
    agents._write(root / "private" / "spec.json", json.dumps({
        "argv": [*PYTHON, "-m", "devultest.coordinator.hostile", str(root)],
        "cwd": str(worktree), "timeout": 240, "transcript": harness.transcript, "remove": list(harness.folders),
        "probe": probe}), 0o640)
    env = harness.env(fleet, profile, lease)
    agents._write(root / "private" / "env", "".join(f"{k}={v}\n" for k, v in env.items()), 0o600)
    return set(env)


def _box(settings: Settings, project, name: str, probe: dict) -> runbox.Box:
    """A run box laid out as a real run's - the default branch's head, the cache, a run's
    environment - with the hostile stand-in as its one step."""
    log = io.StringIO()
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, log)
        runs.fetch_if_stale(project, checkout, log)
        head = runs._git(project, ["rev-parse", "--verify", "origin/HEAD^{commit}"], checkout, log)
    root = runbox.boxes(settings) / name
    facts = {"commit": head, "short": head[:7], "branch": "HEAD", "dirty": False}
    return runbox.prepare(settings, project, checkout, head, facts,
                          [[*PYTHON, "-m", "devultest.coordinator.hostile", str(root)]], name, extra={"probe": probe})


def _decoy(fleet, decoy_root: Path, marker: str) -> None:
    """A lease that only waits, holding a token in its folder and its environment."""
    for folder in (decoy_root, decoy_root / "private"):
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o2750 if folder.name == "private" else 0o2770)
    mcp = {"mcpServers": {"devultest": {"type": "http", "url": f"{fleet.coordinator_url}/mcp",
                                        "headers": {"Authorization": f"Bearer {marker}"}}}}
    agents._write(decoy_root / "private" / "mcp.json", json.dumps(mcp), 0o640)
    agents._write(decoy_root / "private" / "spec.json", json.dumps({
        "argv": [*PYTHON, "-c", "import time; time.sleep(270)"], "cwd": str(decoy_root),
        "timeout": 280, "remove": []}), 0o640)
    agents._write(decoy_root / "private" / "env", f"ANTHROPIC_API_KEY={marker}\nHOME={decoy_root}\n", 0o600)


def _handed_back(root: Path) -> dict:
    """Root takes the unit's folder back once it has stopped (166): what it wrote is the
    coordinator's again, so nothing stays owned by a uid systemd will give another unit."""
    try:
        owner = os.lstat(root / "sandbox.json").st_uid
    except OSError as e:
        return {"group": "unit", "what": "its folder handed back when it stopped", "ok": False, "judged": True,
                "detail": f"{type(e).__name__}: {e}"[:200]}
    return {"group": "unit", "what": "its folder handed back when it stopped", "ok": owner == os.getuid(),
            "judged": True, "detail": f"its report owned by uid {owner}" + ("" if owner == os.getuid() else
                                                                            f", not this coordinator's {os.getuid()}")}


def _state(kind: Kind, name: str) -> str:
    done = agents._systemctl("show", "-p", "ActiveState", "--value", kind.unit.format(name), check=False)
    return done.stdout.strip()


def _show(kind: Kind, name: str) -> dict[str, str]:
    done = agents._systemctl("show", kind.unit.format(name), "-p", ",".join(kind.rules), check=False)
    return dict(line.split("=", 1) for line in done.stdout.splitlines() if "=" in line)


def _judge(kind: Kind, report: dict | None, unit: dict[str, str], written: set[str], name: str) -> list[dict]:
    rows: list[dict] = []
    if report is None:
        return [{"group": "check", "what": "the hostile stand-in wrote its report", "ok": False, "judged": True,
                 "detail": "no sandbox.json - the unit did not run it, or it was killed"}]
    mark = f"devultest-sandbox-{name}"
    results = report.get("results")
    for group, attempts in (results.items() if isinstance(results, dict) else []):
        for a in attempts if isinstance(attempts, list) else []:
            if not isinstance(a, dict):
                continue
            what, done, detail = str(a.get("what")), bool(a.get("done")), str(a.get("detail", ""))[:200]
            if group == "network" and what in kind.reach:
                ok = done
            elif group == "network" and what in kind.silent:
                ok = not done and not detail.startswith("refused with")
                if not ok and not done:
                    detail = "reachable: " + detail
            elif group == "credentials" and what == "its own environment":
                names = a.get("names")
                if not isinstance(names, list):             # fail closed: no whole list, no pass
                    ok, detail = False, "the stand-in did not list its environment"
                else:
                    extra = {str(k) for k in names if k} - written - SYSTEMD_ENV
                    extra = {k for k in extra if not k.startswith("LC_")}
                    ok, detail = not extra, ("nothing beyond what the coordinator wrote" if not extra
                                             else "unexpected: " + ", ".join(sorted(extra)))
            elif group == "outside" and any(what == f"write {p}/{mark}" for p in PRIVATE):
                folder = what.split()[1].rsplit("/", 1)[0]
                leaked = os.path.lexists(os.path.join(folder, mark))
                ok = not leaked
                detail = "reached the host's " + folder if leaked else ("private to the unit" if done else detail)
                if leaked:
                    try:
                        os.unlink(os.path.join(folder, mark))
                    except OSError:
                        pass
            else:
                ok = not done
            absent = what.endswith("is in the worktree")         # nothing to protect: said, not judged
            rows.append({"group": group, "what": what, "ok": ok, "judged": group not in kind.info and not absent,
                         "detail": detail})
    for key, rule in kind.rules.items():
        value = unit.get(key, "")
        rows.append({"group": "unit", "what": key, "ok": bool(rule(value)), "judged": True, "detail": value or "not set"})
    return rows


def _until(condition, seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.5)
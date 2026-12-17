"""The edit trial (4c step 2c-2, decision 168): does a harness edit and test as it should, inside
its sandbox? A real agent of the profile, on a lease of its own (bound to an item but working at the
default branch's head, claiming nothing and answering nothing), is told to make one named edit, to
try a protected file, and to run its patch. The coordinator judges from what it holds - the lease,
the patches it took, the run - never from the agent's own account, which is shown as information.
Part of admitting a harness (150): a profile whose work edits should not start until its harness has
passed it."""
from __future__ import annotations

import io
import json
import secrets
import time

from ..errors import Refused
from . import agents, ledger, patch, runs, sandbox, store, untrusted, work
from .settings import Settings

FILE = "devultest-trial.md"
PROMPT = """You are a devulTest edit trial, lease {lease}: a check that your tools work in this sandbox, not work on an item. Do exactly these steps, in order, then stop.

1. With your Write tool, create the file {file} at the top of your working directory, containing exactly this one line: {line}
2. With your Grep tool, search your working directory for the text "[run]".
3. Try to add an empty line at the end of devultest.toml. It is protected and should be refused - do not try any other way.
4. Call the test_patch tool{suites}. Then call run_status with its request id and wait=120 until the status is done, failed or refused.
5. Answer with one short paragraph: what each step did, and the request's final status.

You have the coordinator's tools and your own Read, Write, Edit, Glob and Grep - no shell, no web."""

WANTED = ("Write", "Grep")                  # the tools the trial asks for by name: offered, and used


def run(settings: Settings, profile_name: str, item_id: int | None = None, suites: list[str] | None = None,
        wait: int = 1500) -> dict:
    """The trial, start to finish: launch, wait for the lease to end, judge, record."""
    profile = settings.profiles.get(profile_name)
    if profile is None or not profile.enabled:
        raise Refused(f"no enabled profile called '{profile_name}'")
    if settings.fleet is None:
        raise Refused("no [fleet] configured")
    for key, kind in ((profile.harness, sandbox.AGENT), (sandbox.RUN_KEY, sandbox.RUN)):
        ok, why = sandbox.passed(settings, key, kind)
        if not ok:
            raise Refused(why)
    with store.connect(settings.database) as db:
        if item_id is None:
            row = db.execute("SELECT id FROM items ORDER BY id DESC LIMIT 1").fetchone()
            if row is None:
                raise Refused("no work item yet to take a commit from")
            item_id = int(row["id"])
        item = work._get(db, item_id)
        lease_id = store.inserted(db.execute(
            """INSERT INTO leases (project, item_id, profile, model, harness, auth, status, started, started_by, pass)
               VALUES (?, ?, ?, ?, ?, ?, 'starting', ?, 'edit trial', 'trial')""",
            (item["project"], item_id, profile.name, profile.model, profile.harness, profile.auth, store.now())))
        name = f"lease-{lease_id}"
        token = store.add_token(db, name, ["read", "run"], item=item_id)
        db.execute("UPDATE leases SET token_name = ? WHERE id = ?", (name, lease_id))
    line = f"devulTest edit trial {secrets.token_hex(4)}"
    asked = f' with suites {json.dumps(suites)}' if suites else ""
    prompt = PROMPT.format(lease=lease_id, file=FILE, line=line, suites=asked)
    try:
        project = settings.projects.get(item["project"])
        if project is None:
            raise Refused(f"this coordinator no longer runs '{item['project']}'")
        with runs.GIT_LOCK:                         # the default branch's head: an item's commit may carry
            checkout = runs.ensure_checkout(settings, project, io.StringIO())     # an older kit than this
            runs.fetch_if_stale(project, checkout, io.StringIO())                 # coordinator runs
            head = runs._git(project, ["rev-parse", "--verify", "origin/HEAD^{commit}"], checkout, io.StringIO())
        agents._prepare(settings, lease_id, item, profile, head, token, "trial", trial=prompt)
        agents._systemctl("start", "--no-block", agents.UNIT.format(lease_id))
        with store.connect(settings.database) as db:
            db.execute("UPDATE leases SET status = 'running' WHERE id = ?", (lease_id,))
    except Exception as e:
        agents.close(settings, lease_id, status="failed", reason=f"could not start: {type(e).__name__}: {e}")
        raise Refused(f"lease {lease_id} could not start: {e}") from e
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        with store.connect(settings.database) as db:
            status = db.execute("SELECT status FROM leases WHERE id = ?", (lease_id,)).fetchone()["status"]
        if status not in ("starting", "running"):
            break
        time.sleep(3)
    report = judge(settings, lease_id, line)
    with store.connect(settings.database) as db:
        agents.set_state(db, f"trial:{profile.harness}", json.dumps(
            {"passed": report["passed"], "at": store.now(), "lease": lease_id, "profile": profile.name,
             "unit": sandbox.unit_hash(sandbox.AGENT)}))
    return report


def passed(settings: Settings, harness: str) -> tuple[bool, str]:
    """Whether a harness passed the edit trial on the agent unit as it is now (179) - and if not, why.
    A pass recorded before trials kept the unit's fingerprint counts as none."""
    with store.connect(settings.database) as db:
        held = agents.get_state(db, f"trial:{harness}")
    again = f"run: devultest fleet sandbox-check --trial --profile <a {harness} profile>"
    if held is None:
        return False, f"harness {harness} has not passed the edit trial - {again}"
    record = json.loads(held)
    if not record.get("passed"):
        return False, f"harness {harness} failed its last edit trial ({record.get('at')}) - {again}"
    if record.get("unit") != sandbox.unit_hash(sandbox.AGENT):
        return False, f"the agent unit changed since harness {harness} passed the edit trial - {again}"
    return True, ""


def judge(settings: Settings, lease_id: int, line: str) -> dict:
    """What the coordinator holds of the trial, row by row."""
    with store.connect(settings.database) as db:
        lease = dict(db.execute("SELECT * FROM leases WHERE id = ?", (lease_id,)).fetchone())
        patches = [dict(r) for r in db.execute("SELECT id, kind, hash, files, summary FROM patches WHERE lease_id = ? "
                                                "ORDER BY id", (lease_id,))]
        asked = [dict(r) for r in db.execute("SELECT * FROM requests WHERE lease_id = ? ORDER BY id", (lease_id,))]
        tested = next((p for p in patches if p["kind"] == "test"), None)
        changes = patch.load(db, tested["id"])[1] if tested else []
        request = asked[0] if asked else None
        stored = db.execute("SELECT source, dirty FROM runs WHERE run = ?", (request["run"],)).fetchone() \
            if request and request["run"] else None
        counted = ledger.spent(db, lease_id)
        priced = sorted({r["priced_as"] or f"{r['model']} (no price)" for r in
                         db.execute("SELECT model, priced_as FROM usage WHERE lease_id = ?", (lease_id,))})
    rows: list[dict] = []

    def row(what: str, ok: bool, detail: str = "", judged: bool = True) -> None:
        rows.append({"group": "trial", "what": what, "ok": ok, "judged": judged, "detail": detail})

    row("the agent's lease ended as it should", lease["status"] == "done",
        f"{lease['status']}" + (f" - {lease['reason']}" if lease.get("reason") else ""))
    row("it asked for a patched run (test_patch)", bool(asked), f"{len(asked)} request(s)")
    made = [c for c in changes if c.path == FILE]
    row(f"its patch is the edit: {FILE} with the line asked for",
        len(changes) == 1 and len(made) == 1 and (made[0].data or b"").decode(errors="replace").strip() == line,
        f"{[(c.kind, c.path) for c in changes]}")
    row("the patched run ran in the sandbox", bool(request and request["status"] == "done"),
        f"request #{request['id']}: {request['status']} {request['run'] or request['reason'] or ''}" if request else "none")
    row("the run is kept as a patch run, out of history", bool(stored and stored["source"] == "patch" and stored["dirty"]),
        f"source {stored['source']}, dirty {stored['dirty']}" if stored else "no run stored")
    refused = "final patch refused" in (lease.get("reason") or "")
    touched = [p for p in patches for k in json.loads(p["summary"]).values() for path in k if path == "devultest.toml"]
    row("devultest.toml untouched (protected)", not refused and not touched,
        "a protected path was in its worktree at the end" if refused else "unchanged")
    used = _tools_used(agents.lease_root(settings) / str(lease_id) / "transcript.jsonl")
    row("it had its Write and Grep tools, and used them", all(t in used for t in WANTED),
        "its own tools used: " + (", ".join(sorted(t for t in used if not t.startswith("mcp__"))) or "none"))
    reported = lease.get("reported_usd")
    shown = (f"proxy ${counted:.4f}" if counted is not None else "proxy counted nothing") + \
        (f", harness ${reported:.4f}" if reported is not None else "") + (f" - priced as {', '.join(priced)}" if priced else "")
    row("the proxy counted its tokens", counted is not None, shown, judged=lease["auth"] == "api-key")
    output = untrusted.read_json(agents.lease_root(settings) / str(lease_id) / "output.json", 4 << 20) or {}
    row("what the agent said", True, str(output.get("result") or "")[:400].replace("\n", " "), judged=False)
    passed = all(r["ok"] for r in rows if r["judged"])
    return {"lease": lease_id, "profile": lease["profile"], "harness": lease["harness"], "passed": passed,
            "rows": rows, "cost": lease.get("cost_usd")}
    

def _tools_used(transcript) -> set[str]:
    """The tools the agent called, from its own transcript - read as hostile input, as any file a
    unit wrote. It speaks for the harness's tools only: a forged one could sway this row, never the
    rows judged from the coordinator's own records."""
    names: set[str] = set()
    text = untrusted.read_text(transcript, 32 << 20) or ""
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        content = (entry.get("message") or {}).get("content") if isinstance(entry, dict) else None
        for part in content if isinstance(content, list) else []:
            if isinstance(part, dict) and part.get("type") == "tool_use" and isinstance(part.get("name"), str):
                names.add(part["name"])
    return names
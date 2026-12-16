"""Work items: what CI runs raise for an agent to look at. One item per suite that failed, moved or
broke, de-duplicated by signature; leased to one holder at a time; cleared once every line it was
seen on runs without it; reopened if it comes back. All of it deterministic - no agent decides any
of this (59)."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from ..errors import Refused
from . import crosscheck, notes, store

BROKEN = ("timeout", "crash", "setup")
VERDICTS = "('pass', 'fail', 'timeout', 'crash', 'setup')"
LEASE_MINUTES = 30
LIVE = ("open", "triaged", "checking", "agreed", "disputed")   # still raised somewhere: clears, takes runs, shows as work
AFTER = {"triage": "triaged"}         # the status a skill's accepted result moves an item to
FIXABLE = ("triaged", "agreed", "disputed")   # what a fix pass may claim - the policy says which (174)
BACK = "CASE status WHEN 'checking' THEN 'triaged' ELSE status END"   # a check pass that ends unfinished

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


# --- what a run raises ------------------------------------------------------------------------------

def raised_by(db: sqlite3.Connection, run_id: int) -> dict[str, dict]:
    """Per suite: what it would be an item for. A broken suite is its status; a suite with a verdict
    is every difference from its diff.json but a failure the baseline already holds. Keys and kinds
    only, never values - the same thing moving twice is one item."""
    raised = {}
    for suite in db.execute("SELECT name, status FROM suites WHERE run_id = ? ORDER BY name",
                            (run_id,)).fetchall():
        if suite["status"] in BROKEN:
            kind, keys = "broken", [suite["status"]]
        elif suite["status"] in ("pass", "fail"):
            rows = db.execute(
                """SELECT kind, key, params FROM differences WHERE run_id = ? AND suite = ?
                   AND (kind != 'failing' OR newly = 1)""", (run_id, suite["name"])).fetchall()
            kind = "differs"
            keys = sorted({f"{r['kind']} {r['key']}"
                           + (r["params"] if r["params"] not in (None, "{}") else "") for r in rows})
        else:
            continue
        if keys:
            text = json.dumps([suite["name"], kind, keys], separators=(",", ":"))
            raised[suite["name"]] = {"kind": kind, "keys": keys,
                                     "signature": hashlib.sha256(text.encode()).hexdigest()[:16]}
    return raised


def on_run(db: sqlite3.Connection, run_id: int) -> list[list]:
    """Called as a run is indexed, in the same transaction. A clean CI run creates, attaches to,
    reopens and clears items; any other run changes none. Returns [action, item id] pairs."""
    run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
    if run["source"] != "ci" or run["dirty"]:
        return []
    now = _iso(_now())
    expire_leases(db, now)
    actions = []
    raised = raised_by(db, run_id)
    for suite, r in raised.items():
        item = db.execute("SELECT * FROM items WHERE project = ? AND signature = ?",
                          (run["project"], r["signature"])).fetchone()
        if item is None:
            item_id = store.inserted(db.execute(
                """INSERT INTO items (project, suite, kind, signature, keys, status, created, updated, issue_wanted)
                   VALUES (?, ?, ?, ?, ?, 'open', ?, ?, 1)""",
                (run["project"], suite, r["kind"], r["signature"], json.dumps(r["keys"]), now,
                 now)))
            action = "created"
        else:
            item_id = item["id"]
            action = {"cleared": "reopened", "closed": "seen while closed"}.get(item["status"], "attached")
            if action == "reopened":
                db.execute("UPDATE items SET status = 'open' WHERE id = ?", (item_id,))
            db.execute("UPDATE items SET updated = ? WHERE id = ?", (now, item_id))
        db.execute("INSERT OR IGNORE INTO item_runs VALUES (?, ?, ?, ?, ?)",
                   (item_id, run_id, run["branch"], run["machine"], now))
        _event(db, item_id, now, action, "coordinator", run_id)
        actions.append([action, item_id])
    return actions + _clear(db, run, raised, now)


def _clear(db: sqlite3.Connection, run: sqlite3.Row, raised: dict, now: str) -> list[list]:
    """Open items seen on this run's line that it did not raise: cleared once the latest CI run on
    every line they were seen on is without them."""
    ran = {row["name"] for row in db.execute(
        f"SELECT name FROM suites WHERE run_id = ? AND status IN {VERDICTS}", (run["id"],))}
    signatures = {r["signature"] for r in raised.values()}
    candidates = db.execute(
        f"""SELECT DISTINCT i.* FROM items i JOIN item_runs ir ON ir.item_id = i.id
           WHERE i.project = ? AND i.status IN ({', '.join('?' * len(LIVE))}) AND ir.branch IS ? AND ir.machine = ?""",
        (run["project"], *LIVE, run["branch"], run["machine"])).fetchall()
    actions = []
    for item in candidates:
        if item["suite"] not in ran or item["signature"] in signatures:
            continue
        lines = db.execute("SELECT DISTINCT branch, machine FROM item_runs WHERE item_id = ?",
                           (item["id"],)).fetchall()
        if not any(_latest_carries(db, item, line["branch"], line["machine"]) for line in lines):
            db.execute("UPDATE items SET status = 'cleared', updated = ? WHERE id = ?",
                       (now, item["id"]))
            _event(db, item["id"], now, "cleared", "coordinator", run["id"])
            actions.append(["cleared", item["id"]])
    return actions


def _latest_carries(db: sqlite3.Connection, item: sqlite3.Row, branch: str | None, machine: str) -> bool:
    latest = db.execute(
        f"""SELECT r.id FROM runs r JOIN suites s ON s.run_id = r.id AND s.name = ?
            WHERE r.project = ? AND r.branch IS ? AND r.machine = ? AND r.source = 'ci'
              AND coalesce(r.dirty, 0) = 0 AND s.status IN {VERDICTS}
            ORDER BY r.started DESC, r.id DESC LIMIT 1""",
        (item["suite"], item["project"], branch, machine)).fetchone()
    return latest is not None and db.execute(
        "SELECT 1 FROM item_runs WHERE item_id = ? AND run_id = ?",
        (item["id"], latest["id"])).fetchone() is not None


# --- leases and hands -------------------------------------------------------------------------------

def expire_leases(db: sqlite3.Connection, now: str | None = None) -> int:
    """Every lease past its expiry is dropped, and the item's log says so. Run before anything that
    reads or changes leases - nothing runs in the background."""
    now = now or _iso(_now())
    rows = db.execute("SELECT id, lease_holder FROM items WHERE lease_expires <= ?", (now,)).fetchall()
    for row in rows:
        db.execute(f"UPDATE items SET lease_holder = NULL, lease_expires = NULL, status = {BACK} WHERE id = ?",
                   (row["id"],))
        _event(db, row["id"], now, "expired", row["lease_holder"])
    return len(rows)


def claim(db: sqlite3.Connection, item_id: int, holder: str, minutes: int = LEASE_MINUTES,
          check: bool = False, fix: bool = False) -> str:
    """Leases an open item to one holder - or, for a check pass, a triaged one, which is 'checking'
    until the check ends (123); or, for a fix pass, a triaged, agreed or disputed one, whose status
    stays as it is. The lease's expiry."""
    now = _now()
    expire_leases(db, _iso(now))
    item = _get(db, item_id)
    if fix and item["status"] not in FIXABLE:
        raise Refused(f"item #{item_id} is {item['status']} - a fix pass takes a triaged, agreed or disputed item")
    wanted = "triaged" if check else "open"
    if not fix and item["status"] != wanted:
        raise Refused(f"item #{item_id} is {item['status']} - only {'a triaged' if check else 'an open'} item "
                      f"can be claimed{' for a check' if check else ''}")
    if item["lease_holder"]:
        raise Refused(f"item #{item_id} is leased to {item['lease_holder']} until {item['lease_expires']}")
    expires = _iso(now + timedelta(minutes=minutes))
    db.execute("UPDATE items SET lease_holder = ?, lease_expires = ?, status = ? WHERE id = ?",
               (holder, expires, "checking" if check else item["status"], item_id))
    _event(db, item_id, _iso(now), "claimed", holder,
           detail=f"{'to check, ' if check else 'to fix, ' if fix else ''}until {expires}")
    return expires


def renew(db: sqlite3.Connection, item_id: int, holder: str, minutes: int = LEASE_MINUTES) -> str:
    """The heartbeat: extends the holder's own live lease. Not logged - it would drown the log."""
    now = _now()
    expire_leases(db, _iso(now))
    _held_by(db, item_id, holder)
    expires = _iso(now + timedelta(minutes=minutes))
    db.execute("UPDATE items SET lease_expires = ? WHERE id = ?", (expires, item_id))
    return expires


def release(db: sqlite3.Connection, item_id: int, holder: str, reason: str = "") -> None:
    now = _iso(_now())
    expire_leases(db, now)
    _held_by(db, item_id, holder)
    db.execute(f"UPDATE items SET lease_holder = NULL, lease_expires = NULL, status = {BACK} WHERE id = ?",
               (item_id,))
    _event(db, item_id, now, "released", holder, detail=reason)


def close(db: sqlite3.Connection, item_id: int, actor: str, reason: str = "") -> None:
    """By hand. A closed item stays closed: runs that raise it again attach and are logged."""
    now = _iso(_now())
    if _get(db, item_id)["status"] == "closed":
        raise Refused(f"item #{item_id} is already closed")
    db.execute("""UPDATE items SET status = 'closed', lease_holder = NULL, lease_expires = NULL,
                  updated = ? WHERE id = ?""", (now, item_id))
    _event(db, item_id, now, "closed", actor, detail=reason)


def submit(db: sqlite3.Connection, item_id: int, holder: str, skill: str, version: str, result: dict,
           model: str | None, harness: str | None) -> dict:
    """A result, already checked against its skill, from the item's lease holder: kept with its
    provenance and its pass - a check if the item was being checked; the item moves on (a triage to
    'triaged', unless runs cleared it meanwhile) and the lease ends."""
    now = _iso(_now())
    expire_leases(db, now)
    _held_by(db, item_id, holder)
    current = _get(db, item_id)["status"]
    which = "check" if current == "checking" else "first"
    result_id = store.inserted(db.execute(
        """INSERT INTO results (item_id, skill, skill_version, author, model, harness, result, created, pass)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (item_id, skill, version, holder, model, harness, json.dumps(result, sort_keys=True), now, which)))
    status = AFTER.get(skill, current) if current in ("open", "checking") else current
    headline = result.get("classification") or ""
    _event(db, item_id, now, "result", holder,
           detail=f"{skill} #{result_id}" + (" (check)" if which == "check" else "") + (f": {headline}" if headline else ""))
    if skill == crosscheck.SKILL and which == "first" and status == "triaged":
        reason = crosscheck.wanted(db, _get(db, item_id), result)       # decided once, as it arrives (125)
        db.execute("UPDATE items SET check_wanted = ? WHERE id = ?", (reason, item_id))
        _event(db, item_id, now, "check", "coordinator", detail=f"wanted: {reason}" if reason else "not wanted")
    elif skill == crosscheck.SKILL and which == "check":
        first = db.execute("""SELECT id FROM results WHERE item_id = ? AND pass = 'first' AND id < ?
                              ORDER BY id DESC LIMIT 1""", (item_id, result_id)).fetchone()
        if first is not None:                                             # reconciled by fields (124)
            compared = crosscheck.record(db, item_id, first["id"], result_id)
            if current == "checking":
                status = "agreed" if compared["agreed"] else "disputed"
            _event(db, item_id, now, "agreed" if compared["agreed"] else "disputed", "coordinator",
                   detail=f"#{first['id']} and #{result_id}" + (f" differ on {', '.join(compared['differ'])}"
                                                                if compared["differ"] else ""))
    db.execute("""UPDATE items SET status = ?, lease_holder = NULL, lease_expires = NULL, updated = ?
                  WHERE id = ?""", (status, now, item_id))
    return {"result": result_id, "item": item_id, "status": status, "pass": which, "skill_version": version}


def want_check(db: sqlite3.Connection, item_id: int, actor: str, reason: str = "") -> str:
    """Asks for a check of a triaged item; the dispatcher starts it within the fleet's limits."""
    item = _get(db, item_id)
    if item["status"] != "triaged":
        raise Refused(f"item #{item_id} is {item['status']} - only a triaged item can be checked")
    if item["check_wanted"]:
        raise Refused(f"item #{item_id} already wants a check: {item['check_wanted']}")
    why = f"asked by {actor}" + (f": {reason.strip()}" if reason.strip() else "")
    now = _iso(_now())
    db.execute("UPDATE items SET check_wanted = ?, updated = ? WHERE id = ?", (why, now, item_id))
    _event(db, item_id, now, "check", actor, detail=f"wanted: {why}")
    return why


def want_issue(db: sqlite3.Connection, item_id: int, actor: str) -> None:
    """An issue for an item that has none - one raised before issues existed (131)."""
    item = _get(db, item_id)
    if item["issue_wanted"]:
        raise Refused(f"item #{item_id} already has an issue" + (f": {item['issue_url']}" if item["issue_url"] else
                                                                   " on its way"))
    db.execute("UPDATE items SET issue_wanted = 1 WHERE id = ?", (item_id,))


def reopen(db: sqlite3.Connection, item_id: int, actor: str) -> None:
    now = _iso(_now())
    if _get(db, item_id)["status"] == "open":
        raise Refused(f"item #{item_id} is already open")
    db.execute("UPDATE items SET status = 'open', updated = ? WHERE id = ?", (now, item_id))
    _event(db, item_id, now, "reopened", actor)


# --- reading ----------------------------------------------------------------------------------------

def items(db: sqlite3.Connection, *, project: str | None = None,
          statuses: tuple[str, ...] | None = ("open",), since: str | None = None, blind: notes.Blind | None = None) -> list[dict]:
    where, args = ["1 = 1"], []
    if project:
        where.append("i.project = ?")
        args.append(project)
    if statuses:
        where.append(f"i.status IN ({', '.join('?' * len(statuses))})")
        args += statuses
    if since:
        where.append("i.updated >= ?")
        args.append(since)
    rows = db.execute(
        f"""SELECT i.*, count(ir.run_id) AS runs, max(ir.attached) AS last_seen,
                   json_group_array(DISTINCT coalesce(ir.branch, '-') || ' ' || ir.machine) AS lines
            FROM items i LEFT JOIN item_runs ir ON ir.item_id = i.id
            WHERE {' AND '.join(where)} GROUP BY i.id ORDER BY i.id""", args).fetchall()
    now = _iso(_now())
    return [{**_item(row, now, blind), "runs": row["runs"], "last_seen": row["last_seen"],
             "lines": sorted(line for line in json.loads(row["lines"]) if line)} for row in rows]


def for_situation(db: sqlite3.Connection, project: str, since: str, blind: notes.Blind | None = None) -> dict:
    return {"open": items(db, project=project, statuses=LIVE, blind=blind),
            "ended": items(db, project=project, statuses=("cleared", "closed"), since=since)}


def show(db: sqlite3.Connection, item_id: int, blind: notes.Blind | None = None) -> dict:
    """One item: what it is, every run it was seen in, and its log - where an agent starts (63).
    Blind, for a check pass: no results, and the log only as it stood when the first pass began."""
    item = _get(db, item_id)
    runs = db.execute("""SELECT r.* FROM item_runs ir JOIN runs r ON r.id = ir.run_id
                         WHERE ir.item_id = ? ORDER BY r.started, r.id""", (item_id,)).fetchall()
    events = db.execute("""SELECT e.at, e.kind, e.actor, e.detail, r.run AS run FROM item_events e
                           LEFT JOIN runs r ON r.id = e.run_id WHERE e.item_id = ? ORDER BY e.id""",
                        (item_id,)).fetchall()
    if blind is not None:
        events = [e for e in events if e["kind"] != "result" and e["at"] <= blind.since]
    shown = {**_item(item, _iso(_now()), blind),
            "runs": [{"run": r["run"], "machine": r["machine"], "branch": r["branch"],
                      "commit": r["short"], "source": r["source"], "ci_attempt": r["ci_attempt"],
                      "started": r["started"], "ci_url": r["ci_url"]} for r in runs],
            "events": sorted([dict(e) for e in events]
                             + [{"at": n["created"], "kind": "note", "actor": n["author"], "run": None,
                                 "detail": n["text"]} for n in notes.on(db, item["project"], "item", item_id, blind)],
                             key=lambda e: e["at"]),
            "results": [{"result": r["id"], "skill": r["skill"], "skill_version": r["skill_version"],
                         "pass": r["pass"], "author": r["author"], "model": r["model"], "harness": r["harness"],
                         "created": r["created"], "result_body": json.loads(r["result"])}
                        for r in db.execute("SELECT * FROM results WHERE item_id = ? ORDER BY id", (item_id,))],
            "comparison": crosscheck.latest(db, item_id) if blind is None else None,
            "verdict": crosscheck.verdict(db, item_id) if blind is None else None,
            "fixes": [] if blind is not None else [
                {"fix": f["id"], "kind": f["kind"], "state": f["state"], "why": f["why"], "started_by": f["started_by"],
                 "profile": f["profile"], "model": f["model"], "harness": f["harness"], "lease": f["lease_id"],
                 "commit": (f["commit_sha"] or "")[:7], "branch": f["branch"], "outcome": f["outcome"],
                 "reason": f["reason"], "result": json.loads(f["result"]) if f["result"] else None,
                 "gate": json.loads(f["gate"]) if f["gate"] else None, "created": f["created"]}
                for f in db.execute("SELECT * FROM fixes WHERE item_id = ? ORDER BY id", (item_id,))],
            "reviews": [] if blind is not None else [
                {"review": r["id"], "fix": r["fix_id"], "state": r["state"], "profile": r["profile"], "model": r["model"],
                 "lease": r["lease_id"], "verdict": json.loads(r["result"])["verdict"] if r["result"] else None,
                 "concerns": len(json.loads(r["result"]).get("concerns", [])) if r["result"] else 0,
                 "probe": r["probe_patch_id"] is not None, "ticks": json.loads(r["ticks"]) if r["ticks"] else None,
                 "outcome": r["outcome"], "reason": r["reason"]}
                for r in db.execute("SELECT * FROM reviews WHERE item_id = ? ORDER BY id", (item_id,))],
            "fix_wanted": json.loads(item["fix_wanted"]) if item["fix_wanted"] and blind is None else None,
            "prs": [] if blind is not None else [
                {"kind": r["kind"], "state": r["state"], "url": r["url"], "number": r["number"], "branch": r["branch"],
                 "base": r["base"], "reason": r["reason"], "human": bool(r["human"])}
                for r in db.execute("SELECT * FROM prs WHERE item_id = ? ORDER BY id", (item_id,))]}
    if blind is not None:
        shown["results"] = []
        shown["hidden"] = ("You are the check pass: another agent's result on this item, and what was noted "
                           "after its pass began, stay hidden until you submit yours.")
    return shown


def blind(db: sqlite3.Connection, holder: str) -> notes.Blind | None:
    """What the holder may not see, if it is a check pass's lease - else None (123)."""
    lease = db.execute("SELECT item_id, pass FROM leases WHERE token_name = ?", (holder,)).fetchone()
    if lease is None or lease["pass"] != "check":
        return None
    item_id = lease["item_id"]
    first = db.execute("""SELECT author, created FROM results WHERE item_id = ? AND pass = 'first'
                          ORDER BY id DESC LIMIT 1""", (item_id,)).fetchone()
    since = first["created"] if first else _iso(_now())
    if first is not None:
        claimed = db.execute("""SELECT max(at) FROM item_events WHERE item_id = ? AND kind = 'claimed'
                                AND actor = ? AND at <= ?""", (item_id, first["author"], first["created"])).fetchone()[0]
        since = claimed or since
    authors = {r[0] for r in db.execute("SELECT author FROM results WHERE item_id = ?", (item_id,))}
    authors |= {r[0] for r in db.execute("SELECT token_name FROM leases WHERE item_id = ? AND token_name IS NOT NULL",
                                         (item_id,))}
    authors.discard(holder)
    return notes.Blind(item_id, since, frozenset(authors))


# --- pieces -----------------------------------------------------------------------------------------

def _item(row: sqlite3.Row, now: str, blind: notes.Blind | None = None) -> dict:
    """An item as it is listed. Why a check is wanted says something of the first result, so a
    check pass does not see it on its own item."""
    live = row["lease_expires"] is not None and row["lease_expires"] > now
    hidden = blind is not None and blind.item == row["id"]
    return {"id": row["id"], "project": row["project"], "suite": row["suite"], "kind": row["kind"],
            "status": row["status"], "signature": row["signature"], "keys": json.loads(row["keys"]),
            "created": row["created"], "updated": row["updated"],
            "check": None if hidden else row["check_wanted"],
            "issue": row["issue_url"],
            "lease": {"holder": row["lease_holder"], "expires": row["lease_expires"]} if live else None}


def _get(db: sqlite3.Connection, item_id: int) -> sqlite3.Row:
    item = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        raise Refused(f"no item #{item_id}")
    return item


def _held_by(db: sqlite3.Connection, item_id: int, holder: str) -> None:
    item = _get(db, item_id)
    if item["lease_holder"] != holder:
        held = f"leased to {item['lease_holder']}" if item["lease_holder"] else "not leased"
        raise Refused(f"item #{item_id} is {held}, not to {holder}")


def _event(db: sqlite3.Connection, item_id: int, at: str, kind: str, actor: str,
           run_id: int | None = None, detail: str = "") -> None:
    db.execute("INSERT INTO item_events (item_id, at, kind, actor, run_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
               (item_id, at, kind, actor, run_id, detail))
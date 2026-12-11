"""What the coordinator answers: the situation, and a key's history. Plain dicts, ready to be JSON -
the HTTP routes return them as they are, and step 5's MCP tools will return the same."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .. import baseline
from . import notes, work

SPAN = re.compile(r"^(\d+)([mhd])$")
CLEAN = "coalesce(r.dirty, 0) = 0"          # a run made from uncommitted changes is no commit's evidence
_UNSET = object()


class BadQuery(Exception):
    pass


# --- what a request asks ---------------------------------------------------------------------------

def since_time(text: str | None, default: str = "24h") -> str:
    """'90m', '24h', '7d' or an ISO time - as the UTC ISO time the pushed column compares with."""
    text = (text or default).strip()
    span = SPAN.match(text)
    if span:
        n = int(span.group(1))
        delta = {"m": timedelta(minutes=n), "h": timedelta(hours=n), "d": timedelta(days=n)}[span.group(2)]
        when = datetime.now(timezone.utc) - delta
    else:
        try:
            when = datetime.fromisoformat(text)
        except ValueError as e:
            raise BadQuery(f"since '{text}' is neither a span (90m, 24h, 7d) nor an ISO time") from e
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
    return when.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_params(items: list[str]) -> dict:
    """NAME=VALUE pairs; each value read as JSON where it is JSON (41, 0.25, true), else as text."""
    params = {}
    for item in items:
        name, sep, text = item.partition("=")
        if not sep or not name:
            raise BadQuery(f"param '{item}' is not NAME=VALUE")
        try:
            params[name] = json.loads(text)
        except ValueError:
            params[name] = text
    return params


def whole(text: str | None, default: int, top: int = 1000) -> int:
    if text is None:
        return default
    if not text.isdigit() or not 0 < int(text) <= top:
        raise BadQuery(f"'{text}' is not a whole number from 1 to {top}")
    return int(text)


# --- the situation ---------------------------------------------------------------------------------

def situation(db: sqlite3.Connection, project: str, since: str, blind: notes.Blind | None = None) -> dict:
    total = db.execute("SELECT count(*) FROM runs WHERE project = ?", (project,)).fetchone()[0]
    by_source = {row["source"]: row["n"] for row in db.execute(
        "SELECT source, count(*) AS n FROM runs WHERE project = ? AND pushed >= ? GROUP BY source",
        (project, since))}
    recent = db.execute("SELECT * FROM runs WHERE project = ? AND pushed >= ? ORDER BY id DESC LIMIT 20",
                        (project, since)).fetchall()
    latest = db.execute(
        f"""SELECT * FROM (
                SELECT r.*, row_number() OVER (PARTITION BY r.branch, r.machine
                                               ORDER BY r.started DESC, r.id DESC) AS place
                FROM runs r WHERE r.project = ? AND {CLEAN})
            WHERE place = 1 ORDER BY branch, machine""", (project,)).fetchall()
    return {"project": project, "since": since, "runs_total": total, "runs_since": by_source,
            "recent": [_run(r) for r in recent], "lines": [_line(db, r) for r in latest],
            "unstable": _unstable(db, project, since), "work": work.for_situation(db, project, since, blind)}


def _line(db: sqlite3.Connection, run: sqlite3.Row) -> dict:
    """The latest clean run of one branch on one machine: its suites, what fails in it and since
    when, and what accepting it would change."""
    suites = {row["name"]: row["status"] for row in db.execute(
        "SELECT name, status FROM suites WHERE run_id = ? ORDER BY name", (run["id"],))}
    changes = db.execute("SELECT coalesce(sum(changes), 0) FROM suites WHERE run_id = ?",
                         (run["id"],)).fetchone()[0]
    failing_rows = db.execute(
        """SELECT suite, key, label, detail FROM checks WHERE run_id = ? AND ok = 0
           ORDER BY suite, grp, place""", (run["id"],)).fetchall()
    failing = [{"suite": row["suite"], "key": row["key"], "label": row["label"], "detail": row["detail"],
                "since": _failing_since(db, run, row["key"])} for row in failing_rows]
    awaiting = [_difference(row) for row in db.execute(
        "SELECT * FROM differences WHERE run_id = ? AND kind != 'failing' ORDER BY rowid",
        (run["id"],)).fetchall()]
    return {**_run(run), "suites": suites, "failing": failing, "awaiting": awaiting,
            "awaiting_untold": changes if changes and not awaiting else 0}


def _failing_since(db: sqlite3.Connection, run: sqlite3.Row, key: str) -> dict:
    """Walks back along the run's branch and machine while the check keeps failing."""
    rows = db.execute(
        f"""SELECT r.run, r.short, c.ok FROM checks c JOIN runs r ON r.id = c.run_id
            WHERE c.key = ? AND r.project = ? AND r.machine = ? AND r.branch IS ? AND {CLEAN}
              AND r.started <= ?
            ORDER BY r.started DESC, r.id DESC LIMIT 500""",
        (key, run["project"], run["machine"], run["branch"], run["started"])).fetchall()
    first, count = None, 0
    for row in rows:
        if row["ok"]:
            break
        first, count = row, count + 1
    return {"since_run": first["run"] if first else run["run"],
            "since_commit": first["short"] if first else run["short"],
            "runs": max(count, 1), "passed_before": len(rows) > count}


def _unstable(db: sqlite3.Connection, project: str, since: str) -> dict:
    """Commits with a run pushed since: any measurement or check that differs between clean runs of
    one commit on one machine and one Godot build. The simulation is deterministic, so each is a
    finding."""
    commits = """SELECT DISTINCT x.commit_sha FROM runs x WHERE x.project = ?
                 AND coalesce(x.dirty, 0) = 0 AND x.commit_sha IS NOT NULL AND x.pushed >= ?"""
    measures = db.execute(
        f"""SELECT r.short, r.machine, m.suite, m.key, m.params, count(DISTINCT r.id) AS runs,
                   json_group_array(DISTINCT m.value) AS seen
            FROM measures m JOIN runs r ON r.id = m.run_id
            WHERE r.project = ? AND {CLEAN} AND m.volatile = 0 AND r.commit_sha IN ({commits})
            GROUP BY r.commit_sha, r.machine, r.godot_hash, m.identity
            HAVING count(DISTINCT m.value) > 1
            ORDER BY r.short, r.machine, m.identity LIMIT 200""", (project, project, since)).fetchall()
    checks = db.execute(
        f"""SELECT r.short, r.machine, c.suite, c.key, count(DISTINCT r.id) AS runs,
                   sum(1 - c.ok) AS failed
            FROM checks c JOIN runs r ON r.id = c.run_id
            WHERE r.project = ? AND {CLEAN} AND r.commit_sha IN ({commits})
            GROUP BY r.commit_sha, r.machine, r.godot_hash, c.key
            HAVING min(c.ok) != max(c.ok)
            ORDER BY r.short, r.machine, c.key LIMIT 200""", (project, project, since)).fetchall()
    return {
        "measures": [{"commit": row["short"], "machine": row["machine"], "suite": row["suite"],
                      "key": row["key"], "params": json.loads(row["params"]), "runs": row["runs"],
                      "values": [json.loads(v) for v in json.loads(row["seen"])]} for row in measures],
        "checks": [{"commit": row["short"], "machine": row["machine"], "suite": row["suite"],
                    "key": row["key"], "runs": row["runs"], "failed": row["failed"]} for row in checks],
    }


# --- a key's history -------------------------------------------------------------------------------

def history(db: sqlite3.Connection, project: str, key: str, blind: notes.Blind | None = None, **filters) -> dict:
    """A measurement or a check across runs, with the notes on its key."""
    return {**_history(db, project, key, **filters), "notes": notes.on(db, project, "key", key, blind)}


def _history(db: sqlite3.Connection, project: str, key: str, *, params: dict | None = None,
            machine: str | None = None, branch: str | None = None, source: str | None = None,
            dirty: bool = False, limit: int = 50) -> dict:
    """A measurement (one parameter set, or a summary of every set) or a check, newest `limit` runs."""
    where, args = ["r.project = ?"], [project]
    for column, value in (("machine", machine), ("branch", branch), ("source", source)):
        if value:
            where.append(f"r.{column} = ?")
            args.append(value)
    if not dirty:
        where.append(CLEAN)
    filters = " AND ".join(where)

    sets = db.execute(f"""SELECT DISTINCT m.identity, m.params FROM measures m
                          JOIN runs r ON r.id = m.run_id WHERE m.key = ? AND {filters}
                          ORDER BY m.identity""", (key, *args)).fetchall()
    if sets:
        return _measure_history(db, key, sets, params, filters, args, limit)
    found = _check_history(db, key, filters, args, limit)
    if found is not None:
        return found
    like = "%" + key.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    similar = [row[0] for row in db.execute(
        """SELECT key FROM (SELECT DISTINCT key FROM measures WHERE key LIKE ? ESCAPE '\\'
                            UNION SELECT DISTINCT key FROM checks WHERE key LIKE ? ESCAPE '\\')
           ORDER BY key LIMIT 20""", (like, like))]
    return {"kind": "none", "key": key, "similar": similar}


def _measure_history(db, key, sets, params, filters, args, limit) -> dict:
    known = {row["identity"]: json.loads(row["params"]) for row in sets}
    if params is not None:
        identity = baseline.identity(key, params)
        if identity not in known:
            raise BadQuery(f"'{key}' has no parameter set {_compact(params)} - it has: "
                           + ", ".join(_compact(p) for p in known.values()))
    elif len(known) == 1:
        identity = next(iter(known))
    else:
        return {"kind": "sets", "key": key, "sets": _sets(db, key, known, filters, args)}

    rows = db.execute(f"""SELECT r.*, m.value AS value, m.unit AS unit FROM measures m
                          JOIN runs r ON r.id = m.run_id WHERE m.identity = ? AND {filters}
                          ORDER BY r.started DESC, r.id DESC LIMIT ?""",
                      (identity, *args, limit)).fetchall()
    series, previous = [], {}
    for row in reversed(rows):                                  # oldest first
        value = json.loads(row["value"])
        line = (row["branch"], row["machine"])               # change along one branch on one machine
        before = previous.get(line, _UNSET)
        entry = {**_run(row), "value": value, "same": None, "delta": None}
        if before is not _UNSET:
            entry["same"] = before == value
            if _number(value) and _number(before):
                entry["delta"] = value - before
        previous[line] = value
        series.append(entry)
    return {"kind": "measure", "key": key, "params": known[identity],
            "unit": rows[0]["unit"] if rows else "", "rows": series}


def _sets(db, key, known, filters, args) -> list[dict]:
    rows = db.execute(f"""SELECT m.identity, r.machine, m.value FROM measures m
                          JOIN runs r ON r.id = m.run_id WHERE m.key = ? AND {filters}
                          ORDER BY r.started, r.id""", (key, *args)).fetchall()
    out = {identity: {"params": p, "machines": {}} for identity, p in known.items()}
    for row in rows:
        m = out[row["identity"]]["machines"].setdefault(
            row["machine"], {"runs": 0, "values": set(), "latest": None})
        m["runs"] += 1
        m["values"].add(row["value"])
        m["latest"] = json.loads(row["value"])
    for s in out.values():
        for m in s["machines"].values():
            m["values_seen"] = len(m.pop("values"))
    return list(out.values())


def _check_history(db, key, filters, args, limit) -> dict | None:
    rows = db.execute(f"""SELECT r.*, c.ok AS ok, c.label AS label, c.detail AS detail
                          FROM checks c JOIN runs r ON r.id = c.run_id WHERE c.key = ? AND {filters}
                          ORDER BY r.started DESC, r.id DESC LIMIT ?""",
                      (key, *args, limit)).fetchall()
    if not rows:
        return None
    streaks: dict[tuple, dict] = {}
    for row in rows:                                            # newest first
        line = (row["branch"], row["machine"])
        s = streaks.get(line)
        if s is None:
            s = streaks[line] = {"branch": row["branch"], "machine": row["machine"],
                                 "ok": bool(row["ok"]), "runs": 0, "whole": True, "open": True}
        if not s["open"]:
            continue
        if bool(row["ok"]) == s["ok"]:
            s["runs"] += 1
            s["since_run"], s["since_commit"] = row["run"], row["short"]
        else:
            s["open"], s["whole"] = False, False
    for s in streaks.values():
        del s["open"]
    return {"kind": "check", "key": key, "label": rows[0]["label"],
            "streaks": sorted(streaks.values(), key=lambda s: (s["branch"] or "", s["machine"])),
            "rows": [{**_run(r), "ok": bool(r["ok"]), "detail": r["detail"]} for r in reversed(rows)]}


# --- one run ---------------------------------------------------------------------------------------

def project_of(db: sqlite3.Connection, known, given: str | None) -> str:
    """The project asked for - or, when none is named, the only one this coordinator holds."""
    if given:
        return given
    names = sorted({row[0] for row in db.execute("SELECT DISTINCT project FROM runs")} | set(known))
    if len(names) == 1:
        return names[0]
    raise BadQuery("name the project - this coordinator holds "
                   + (", ".join(names) if names else "none yet"))


def find_run(db: sqlite3.Connection, project: str, run: str, machine: str | None = None) -> sqlite3.Row:
    rows = db.execute("SELECT * FROM runs WHERE project = ? AND run = ?"
                      + (" AND machine = ?" if machine else ""),
                      (project, run, machine) if machine else (project, run)).fetchall()
    if not rows:
        raise BadQuery(f"no run '{run}' of {project}" + (f" on {machine}" if machine else ""))
    if len(rows) > 1:
        raise BadQuery(f"run '{run}' exists on {', '.join(r['machine'] for r in rows)} - name the machine")
    return rows[0]


def get_run(db: sqlite3.Connection, project: str, run: str, machine: str | None = None,
            blind: notes.Blind | None = None) -> dict:
    r = find_run(db, project, run, machine)
    suites = [{k: row[k] for k in row.keys() if k != "run_id"} for row in db.execute(
        "SELECT * FROM suites WHERE run_id = ? ORDER BY name", (r["id"],))]
    return {**_run(r), "project": project, "commit_sha": r["commit_sha"], "godot": r["godot"],
            "godot_hash": r["godot_hash"], "ended": r["ended"], "pushed": r["pushed"],
            "pushed_by": r["pushed_by"], "suites": suites, "notes": notes.on(db, project, "run", r["id"], blind)}


def get_diff(db: sqlite3.Connection, project: str, run: str, suite: str | None = None,
             machine: str | None = None) -> dict:
    r = find_run(db, project, run, machine)
    rows = db.execute("SELECT * FROM differences WHERE run_id = ?" + (" AND suite = ?" if suite else "")
                      + " ORDER BY rowid", (r["id"], suite) if suite else (r["id"],)).fetchall()
    changes = db.execute("SELECT coalesce(sum(changes), 0) + coalesce(sum(newly_failing), 0) FROM suites "
                         "WHERE run_id = ?" + (" AND name = ?" if suite else ""),
                         (r["id"], suite) if suite else (r["id"],)).fetchone()[0]
    return {"run": _run(r), "suite": suite, "differences": [_difference(row) for row in rows],
            "details_missing": bool(changes) and not rows}


def get_failures(db: sqlite3.Connection, project: str, run: str, suite: str | None = None,
                 machine: str | None = None) -> dict:
    r = find_run(db, project, run, machine)
    only, args = (" AND suite = ?", (r["id"], suite)) if suite else ("", (r["id"],))
    suites = db.execute("SELECT name, status, exit FROM suites WHERE run_id = ? AND status != 'pass'"
                        + (" AND name = ?" if suite else "") + " ORDER BY name", args).fetchall()
    checks = db.execute("SELECT suite, grp AS grp, key, label, detail FROM checks WHERE run_id = ? AND ok = 0"
                        + only + " ORDER BY suite, grp, place", args).fetchall()
    errors = db.execute("""SELECT suite, grp, type, message, source FROM events WHERE run_id = ?
                           AND type IN ('error', 'script', 'shader') AND expected = 0""" + only,
                        args).fetchall()
    return {"run": _run(r), "suites": [dict(s) for s in suites],
            "checks": [{**dict(c), "group": c["grp"]} for c in checks],
            "errors": [{**dict(e), "group": e["grp"]} for e in errors]}


def get_log(db: sqlite3.Connection, project: str, run: str, suite: str, machine: str | None = None,
            tail: int = 200) -> dict:
    r = find_run(db, project, run, machine)
    if db.execute("SELECT 1 FROM suites WHERE run_id = ? AND name = ?", (r["id"], suite)).fetchone() is None:
        raise BadQuery(f"run '{run}' has no suite '{suite}'")
    path = Path(r["folder"]) / f"{suite}.log"
    if not path.is_file():
        raise BadQuery(f"run '{run}' was pushed without {suite}.log")
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return {"run": _run(r), "suite": suite, "lines": len(lines), "tail": lines[-tail:]}


# --- pieces ----------------------------------------------------------------------------------------

def _run(row: sqlite3.Row) -> dict:
    return {"run": row["run"], "machine": row["machine"], "source": row["source"],
            "ci_attempt": row["ci_attempt"], "branch": row["branch"], "commit": row["short"],
            "dirty": bool(row["dirty"]), "exit": row["exit"], "started": row["started"],
            "ci_url": row["ci_url"]}


def _difference(row: sqlite3.Row) -> dict:
    return {"suite": row["suite"], "kind": row["kind"], "key": row["key"],
            "params": _loads(row["params"]), "label": row["label"],
            "before": _loads(row["before"]), "after": _loads(row["after"]), "unit": row["unit"]}


def _loads(text: str | None):
    return None if text is None else json.loads(text)


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _compact(params: dict) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))
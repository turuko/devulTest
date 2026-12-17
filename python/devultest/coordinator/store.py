"""The coordinator's database: one SQLite file. Runs, their suites and every record in them, and
the tokens that may reach it. A connection per call - SQLite connections stay on their thread."""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .. import baseline, records

# Each entry takes the database from version i to i + 1; PRAGMA user_version says where it is.
SCHEMA = [
    """
    CREATE TABLE tokens (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, hash TEXT NOT NULL UNIQUE,
        scopes TEXT NOT NULL, created TEXT NOT NULL, revoked TEXT);
    CREATE TABLE runs (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, machine TEXT NOT NULL, run TEXT NOT NULL,
        platform TEXT, commit_sha TEXT, short TEXT, branch TEXT, dirty INTEGER, runner TEXT,
        godot TEXT, godot_hash TEXT, started TEXT, ended TEXT, exit INTEGER, strict INTEGER,
        source TEXT NOT NULL, ci_url TEXT, ci_event TEXT, ci_ref TEXT,
        pushed TEXT NOT NULL, pushed_by TEXT NOT NULL, content_hash TEXT NOT NULL, folder TEXT NOT NULL,
        UNIQUE (project, machine, run));
    CREATE TABLE suites (
        run_id INTEGER NOT NULL REFERENCES runs(id), name TEXT NOT NULL, status TEXT, exit INTEGER,
        duration_s REAL, checks INTEGER, failed INTEGER, errors INTEGER, warnings INTEGER,
        against TEXT, changes INTEGER, newly_failing INTEGER, moved INTEGER,
        PRIMARY KEY (run_id, name));
    CREATE TABLE checks (
        run_id INTEGER NOT NULL REFERENCES runs(id), suite TEXT NOT NULL, key TEXT NOT NULL,
        label TEXT, ok INTEGER NOT NULL, grp TEXT, place INTEGER, detail TEXT);
    CREATE INDEX checks_by_key ON checks (key, run_id);
    CREATE TABLE measures (
        run_id INTEGER NOT NULL REFERENCES runs(id), suite TEXT NOT NULL, key TEXT NOT NULL,
        identity TEXT NOT NULL, params TEXT NOT NULL, value TEXT NOT NULL, value_num REAL,
        unit TEXT, volatile INTEGER NOT NULL);
    CREATE INDEX measures_by_identity ON measures (identity, run_id);
    CREATE TABLE events (
        run_id INTEGER NOT NULL REFERENCES runs(id), suite TEXT NOT NULL, type TEXT NOT NULL,
        message TEXT, source TEXT, expected INTEGER, grp TEXT);
    """,
    """
    ALTER TABLE runs ADD COLUMN ci_attempt INTEGER;
    CREATE INDEX runs_by_line ON runs (project, branch, machine, started);
    CREATE INDEX checks_failing ON checks (run_id) WHERE ok = 0;
    CREATE TABLE differences (
        run_id INTEGER NOT NULL REFERENCES runs(id), suite TEXT NOT NULL, kind TEXT NOT NULL,
        key TEXT NOT NULL, params TEXT, label TEXT, before TEXT, after TEXT, unit TEXT,
        newly INTEGER);
    CREATE INDEX differences_by_run ON differences (run_id);
    """,
    """
    CREATE TABLE items (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, suite TEXT NOT NULL, kind TEXT NOT NULL,
        signature TEXT NOT NULL, keys TEXT NOT NULL, status TEXT NOT NULL,
        created TEXT NOT NULL, updated TEXT NOT NULL, lease_holder TEXT, lease_expires TEXT,
        UNIQUE (project, signature));
    CREATE INDEX items_by_status ON items (project, status);
    CREATE TABLE item_runs (
        item_id INTEGER NOT NULL REFERENCES items(id), run_id INTEGER NOT NULL REFERENCES runs(id),
        branch TEXT, machine TEXT NOT NULL, attached TEXT NOT NULL,
        PRIMARY KEY (item_id, run_id));
    CREATE INDEX item_runs_by_line ON item_runs (branch, machine);
    CREATE TABLE item_events (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id), at TEXT NOT NULL,
        kind TEXT NOT NULL, actor TEXT NOT NULL, run_id INTEGER REFERENCES runs(id), detail TEXT);
    CREATE INDEX item_events_by_item ON item_events (item_id, id);
    """,
    """
    CREATE TABLE notes (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, target_kind TEXT NOT NULL, target TEXT NOT NULL,
        author TEXT NOT NULL, text TEXT NOT NULL, created TEXT NOT NULL);
    CREATE INDEX notes_by_target ON notes (project, target_kind, target);
    CREATE TABLE requests (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, ref TEXT NOT NULL, suites TEXT NOT NULL,
        params TEXT NOT NULL, requested_by TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL,
        started TEXT, ended TEXT, commit_sha TEXT, run TEXT, exit INTEGER, reason TEXT);
    CREATE INDEX requests_by_status ON requests (status, id);
    """,
    """
    CREATE TABLE results (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id), skill TEXT NOT NULL,
        skill_version TEXT NOT NULL, author TEXT NOT NULL, model TEXT, harness TEXT,
        result TEXT NOT NULL, created TEXT NOT NULL);
    CREATE INDEX results_by_item ON results (item_id, id);
    """,
    """
    CREATE TABLE lessons (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, target TEXT NOT NULL, half TEXT NOT NULL,
        skill TEXT, text TEXT NOT NULL, author TEXT NOT NULL, model TEXT, harness TEXT,
        item_id INTEGER, run_id INTEGER, status TEXT NOT NULL, created TEXT NOT NULL,
        attempts INTEGER NOT NULL, last_error TEXT, repo TEXT, issue INTEGER, url TEXT,
        filed TEXT, closed TEXT);
    CREATE INDEX lessons_by_author ON lessons (author, created);
    """,
    """
    ALTER TABLE tokens ADD COLUMN item_id INTEGER;
    CREATE TABLE leases (
        id INTEGER PRIMARY KEY, project TEXT NOT NULL, item_id INTEGER NOT NULL REFERENCES items(id),
        profile TEXT NOT NULL, model TEXT NOT NULL, harness TEXT NOT NULL, auth TEXT NOT NULL,
        status TEXT NOT NULL, started TEXT NOT NULL, ended TEXT, exit INTEGER, seconds REAL,
        cost_usd REAL, result_id INTEGER, reason TEXT, started_by TEXT NOT NULL, token_name TEXT);
    CREATE INDEX leases_by_status ON leases (status, id);
    CREATE TABLE fleet_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated TEXT NOT NULL);
    """,
    """
    ALTER TABLE leases ADD COLUMN pass TEXT NOT NULL DEFAULT 'first';
    ALTER TABLE results ADD COLUMN pass TEXT NOT NULL DEFAULT 'first';
    """,
    """
    ALTER TABLE items ADD COLUMN check_wanted TEXT;
    CREATE TABLE comparisons (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id),
        first_id INTEGER NOT NULL REFERENCES results(id), check_id INTEGER NOT NULL REFERENCES results(id),
        agreed INTEGER NOT NULL, fields TEXT NOT NULL, created TEXT NOT NULL);
    CREATE INDEX comparisons_by_item ON comparisons (item_id, id);
    """,
    """
    CREATE TABLE verdicts (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id),
        classification TEXT NOT NULL, recommendation TEXT NOT NULL, commit_sha TEXT,
        like_result INTEGER REFERENCES results(id), note TEXT, given_by TEXT NOT NULL,
        source TEXT NOT NULL, created TEXT NOT NULL);
    CREATE INDEX verdicts_by_item ON verdicts (item_id, id);
    CREATE TABLE rejections (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id), skill TEXT NOT NULL,
        skill_version TEXT NOT NULL, author TEXT NOT NULL, model TEXT, harness TEXT,
        reasons TEXT NOT NULL, created TEXT NOT NULL);
    """,
    """
    ALTER TABLE items ADD COLUMN issue_wanted INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE items ADD COLUMN issue_repo TEXT;
    ALTER TABLE items ADD COLUMN issue_number INTEGER;
    ALTER TABLE items ADD COLUMN issue_url TEXT;
    ALTER TABLE items ADD COLUMN issue_state TEXT;
    ALTER TABLE items ADD COLUMN issue_event INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE items ADD COLUMN issue_comment INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE items ADD COLUMN issue_ticks TEXT;
    ALTER TABLE items ADD COLUMN issue_body TEXT;
    """,
    """
    CREATE TABLE ci_completions (
        repo TEXT NOT NULL, run_id INTEGER NOT NULL, attempt INTEGER NOT NULL, conclusion TEXT,
        head_sha TEXT, head_branch TEXT, workflow TEXT, completed TEXT NOT NULL,
        PRIMARY KEY (repo, run_id, attempt));
    """,
    """
    CREATE TABLE prs (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id), kind TEXT NOT NULL,
        verdict_id INTEGER REFERENCES verdicts(id), repo TEXT, number INTEGER, url TEXT, branch TEXT,
        base TEXT, head_sha TEXT, state TEXT NOT NULL, human INTEGER NOT NULL DEFAULT 0, reason TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL, updated TEXT NOT NULL);
    CREATE INDEX prs_by_item ON prs (item_id, id);
    CREATE INDEX prs_by_number ON prs (repo, number);
    CREATE UNIQUE INDEX prs_one_live ON prs (item_id, kind) WHERE state IN ('building', 'open');
    """,
    """
    CREATE TABLE patches (
        id INTEGER PRIMARY KEY, lease_id INTEGER NOT NULL REFERENCES leases(id), project TEXT NOT NULL,
        commit_sha TEXT NOT NULL, kind TEXT NOT NULL, hash TEXT NOT NULL, files INTEGER NOT NULL,
        bytes INTEGER NOT NULL, summary TEXT NOT NULL, body BLOB NOT NULL, created TEXT NOT NULL);
    CREATE INDEX patches_by_lease ON patches (lease_id, id);
    ALTER TABLE requests ADD COLUMN patch_id INTEGER REFERENCES patches(id);
    ALTER TABLE requests ADD COLUMN lease_id INTEGER REFERENCES leases(id);
    ALTER TABLE leases ADD COLUMN commit_sha TEXT;
    ALTER TABLE leases ADD COLUMN edits INTEGER NOT NULL DEFAULT 0;
    """,
    """
    ALTER TABLE leases ADD COLUMN scope TEXT;
    ALTER TABLE leases ADD COLUMN test_runs INTEGER;
    ALTER TABLE items ADD COLUMN fix_wanted TEXT;
    CREATE TABLE fixes (
        id INTEGER PRIMARY KEY, item_id INTEGER NOT NULL REFERENCES items(id), project TEXT NOT NULL,
        kind TEXT NOT NULL, why TEXT NOT NULL, started_by TEXT NOT NULL, automatic INTEGER NOT NULL,
        lease_id INTEGER REFERENCES leases(id), profile TEXT, model TEXT, harness TEXT,
        commit_sha TEXT, branch TEXT, reference_run INTEGER REFERENCES runs(id), state TEXT NOT NULL,
        result TEXT, skill_version TEXT, patch_id INTEGER REFERENCES patches(id),
        request_id INTEGER REFERENCES requests(id), gate TEXT, outcome REAL, reason TEXT,
        created TEXT NOT NULL, updated TEXT NOT NULL);
    CREATE INDEX fixes_by_item ON fixes (item_id, id);
    CREATE INDEX fixes_by_writer ON fixes (profile, model, harness);
    CREATE UNIQUE INDEX fixes_one_live ON fixes (item_id) WHERE state IN ('writing', 'gating');
    """,
    """
    ALTER TABLE prs ADD COLUMN fix_id INTEGER REFERENCES fixes(id);
    ALTER TABLE prs ADD COLUMN check_run INTEGER;
    ALTER TABLE prs ADD COLUMN cleared_said INTEGER NOT NULL DEFAULT 0;
    """,
    """
    ALTER TABLE leases ADD COLUMN base_patch_id INTEGER REFERENCES patches(id);
    CREATE TABLE reviews (
        id INTEGER PRIMARY KEY, fix_id INTEGER NOT NULL REFERENCES fixes(id), item_id INTEGER NOT NULL REFERENCES items(id),
        lease_id INTEGER REFERENCES leases(id), profile TEXT, model TEXT, harness TEXT, state TEXT NOT NULL,
        result TEXT, skill_version TEXT, probe_patch_id INTEGER REFERENCES patches(id), ticks TEXT,
        outcome REAL, reason TEXT, created TEXT NOT NULL, updated TEXT NOT NULL);
    CREATE INDEX reviews_by_fix ON reviews (fix_id, id);
    CREATE INDEX reviews_by_reviewer ON reviews (profile, model, harness);
    CREATE UNIQUE INDEX reviews_one_live ON reviews (fix_id) WHERE state = 'reviewing';
    """,
    """
    ALTER TABLE lessons ADD COLUMN edits TEXT;
    ALTER TABLE lessons ADD COLUMN pr_state TEXT;
    ALTER TABLE lessons ADD COLUMN pr_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE lessons ADD COLUMN pr_number INTEGER;
    ALTER TABLE lessons ADD COLUMN pr_url TEXT;
    ALTER TABLE lessons ADD COLUMN pr_branch TEXT;
    ALTER TABLE lessons ADD COLUMN pr_reason TEXT;
    """,
    """
    ALTER TABLE leases ADD COLUMN budget_usd REAL;
    ALTER TABLE leases ADD COLUMN reported_usd REAL;
    CREATE TABLE usage (
        id INTEGER PRIMARY KEY, lease_id INTEGER NOT NULL REFERENCES leases(id), at TEXT NOT NULL,
        provider TEXT NOT NULL, model TEXT, priced_as TEXT, input INTEGER NOT NULL, cached INTEGER NOT NULL,
        cache_write INTEGER NOT NULL, output INTEGER NOT NULL, cost_usd REAL NOT NULL);
    CREATE INDEX usage_by_lease ON usage (lease_id, id);
    """,
]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def inserted(cursor: sqlite3.Cursor) -> int:
    """The id of the row an INSERT just made - never None after one; typed so."""
    if cursor.lastrowid is None:
        raise RuntimeError("an INSERT made no row")
    return cursor.lastrowid


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """A connection, the schema brought up to date, committed on success, rolled back otherwise."""
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    try:
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "wal":   # set once; switching needs the file alone
            db.execute("PRAGMA journal_mode = WAL")
        db.execute("PRAGMA foreign_keys = ON")
        _migrate(db)
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def _migrate(db: sqlite3.Connection) -> None:
    """Brings the schema up to date - once, however many threads and processes connect at the same
    moment: the version is read again under a write lock, and each step is one transaction."""
    if db.execute("PRAGMA user_version").fetchone()[0] >= len(SCHEMA):
        return
    db.execute("BEGIN IMMEDIATE")
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        for step in range(version, len(SCHEMA)):
            for statement in _statements(SCHEMA[step]):
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {step + 1}")
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _statements(script: str) -> list[str]:
    """A schema step's statements, one by one - executescript would commit the lock away."""
    out, current = [], ""
    for line in script.splitlines(keepends=True):
        current += line
        if sqlite3.complete_statement(current):
            out.append(current.strip())
            current = ""
    return [s for s in out if s.rstrip(";").strip()]


# --- tokens ---------------------------------------------------------------------------------------

def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def add_token(db: sqlite3.Connection, name: str, scopes: list[str], item: int | None = None) -> str:
    """A new token, returned once; only its hash is kept. A lease's token is bound to its item."""
    token = "dvt_" + secrets.token_urlsafe(32)
    db.execute("INSERT INTO tokens (name, hash, scopes, created, item_id) VALUES (?, ?, ?, ?, ?)",
               (name, _hash(token), " ".join(sorted(set(scopes))), now(), item))
    return token


def check_token(db: sqlite3.Connection, token: str, scope: str) -> str | None:
    """The token's name, when it is live and has the scope; otherwise None."""
    row = db.execute("SELECT name, scopes FROM tokens WHERE hash = ? AND revoked IS NULL",
                     (_hash(token),)).fetchone()
    return row["name"] if row is not None and scope in row["scopes"].split() else None


def token_info(db: sqlite3.Connection, token: str) -> tuple[str, list[str], int | None] | None:
    """A live token's name, scopes and the item it is bound to - for MCP, where each tool checks
    its own scope."""
    row = db.execute("SELECT name, scopes, item_id FROM tokens WHERE hash = ? AND revoked IS NULL",
                     (_hash(token),)).fetchone()
    return None if row is None else (row["name"], row["scopes"].split(), row["item_id"])


def tokens(db: sqlite3.Connection) -> list[sqlite3.Row]:
    return db.execute("SELECT name, scopes, created, revoked FROM tokens ORDER BY id").fetchall()


def revoke_token(db: sqlite3.Connection, name: str) -> bool:
    return db.execute("UPDATE tokens SET revoked = ? WHERE name = ? AND revoked IS NULL",
                      (now(), name)).rowcount > 0


# --- runs -----------------------------------------------------------------------------------------

def find_run(db: sqlite3.Connection, project: str, machine: str, run: str) -> sqlite3.Row | None:
    return db.execute("SELECT id, content_hash FROM runs WHERE project = ? AND machine = ? AND run = ?",
                      (project, machine, run)).fetchone()


def add_run(db: sqlite3.Connection, folder: Path, manifest: dict, origin: dict, content_hash: str,
            pushed_by: str) -> int:
    """A run, its suites, every check, measurement and event in its results files, and what its
    diff.json says changed against the baseline."""
    git, godot = manifest.get("git") or {}, manifest.get("godot") or {}
    attempt = origin.get("ci_attempt")
    cursor = db.execute(
        """INSERT INTO runs (project, machine, run, platform, commit_sha, short, branch, dirty,
               runner, godot, godot_hash, started, ended, exit, strict, source, ci_url, ci_event,
               ci_ref, pushed, pushed_by, content_hash, folder, ci_attempt)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (manifest["project"], manifest["machine"], manifest["run"], manifest.get("platform"),
         git.get("commit"), git.get("short"), git.get("branch"), _flag(git.get("dirty")),
         manifest.get("runner"), godot.get("version"), godot.get("hash"), manifest.get("started"),
         manifest.get("ended"), manifest.get("exit"), _flag(manifest.get("strict")),
         origin.get("source", "local"), origin.get("ci_url"), origin.get("ci_event"),
         origin.get("ci_ref"), now(), pushed_by, content_hash, str(folder),
         attempt if isinstance(attempt, int) and not isinstance(attempt, bool) else None))
    run_id = inserted(cursor)
    diffs = manifest.get("diff") or {}
    for name, entry in (manifest.get("suites") or {}).items():
        d = diffs.get(name) or {}
        db.execute("INSERT INTO suites VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (run_id, name, entry.get("status"), entry.get("exit"), entry.get("duration_s"),
                    entry.get("checks"), len(entry.get("failed") or []), entry.get("errors"),
                    entry.get("warnings"), d.get("against"), d.get("changes"),
                    d.get("newly_failing"), d.get("moved")))
        results = records.read(folder / f"{name}.jsonl")
        if results is not None:
            _add_records(db, run_id, name, results)
    differences = folder / "diff.json"
    if differences.is_file():
        _add_differences(db, run_id, json.loads(differences.read_text(encoding="utf-8")))
    return run_id


def _add_differences(db: sqlite3.Connection, run_id: int, data: dict) -> None:
    """diff.json: what the runner found against the baseline, a row per difference."""
    rows = []
    for suite, d in (data.get("suites") or {}).items():
        for f in d.get("failing", []):
            rows.append((suite, "failing", f["key"], None, f.get("label"), None, None, None,
                         int(bool(f.get("newly")))))
        for f in d.get("fixed", []):
            rows.append((suite, "fixed", f["key"], None, f.get("label"), None, None, None, None))
        for m in d.get("moved", []):
            rows.append((suite, "moved", m["key"], _json(m.get("params") or {}), None,
                         _json(m.get("before")), _json(m.get("after")), m.get("unit"), None))
        for c in d.get("labels", []):
            rows.append((suite, "label", c["key"], None, None, _json(c.get("before")),
                         _json(c.get("after")), None, None))
        for r in d.get("renamed", []):
            rows.append((suite, "renamed", r["after"], None, None, _json(r["before"]),
                         _json(r["after"]), None, None))
        for kind, field in (("appeared", "appeared"), ("vanished", "vanished"),
                            ("warning", "new_warnings")):
            rows += [(suite, kind, text, None, None, None, None, None, None)
                     for text in d.get(field, [])]
    db.executemany("INSERT INTO differences VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   [(run_id, *row) for row in rows])


def _json(value: object) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True)


def _add_records(db: sqlite3.Connection, run_id: int, suite: str, results: records.ResultsFile) -> None:
    places: dict[str, int] = {}
    checks = []
    for r in results.checks:
        group = r.get("group", "")
        place = places.get(group, 0)          # the same place a baseline gives it
        places[group] = place + 1
        checks.append((run_id, suite, r.get("key", ""), r.get("label", ""), int(bool(r.get("ok"))),
                       group, place, r.get("detail") or ""))
    db.executemany("INSERT INTO checks VALUES (?, ?, ?, ?, ?, ?, ?, ?)", checks)

    measures = []
    for r in results.of_kind("measure"):
        key, params, value = r.get("key", ""), r.get("params") or {}, r.get("value")
        number = float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None
        measures.append((run_id, suite, key, baseline.identity(key, params),
                         json.dumps(params, sort_keys=True), json.dumps(value), number,
                         r.get("unit", ""), int(bool(r.get("volatile")))))
    db.executemany("INSERT INTO measures VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", measures)

    events = [(run_id, suite, r.get("type", ""), r.get("message", ""), r.get("source", ""),
               int(bool((r.get("data") or {}).get("expected"))), r.get("group", ""))
              for r in results.of_kind("event")]
    db.executemany("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)", events)


def recent_runs(db: sqlite3.Connection, limit: int) -> list[sqlite3.Row]:
    return db.execute(
        """SELECT r.*, (SELECT group_concat(s.name || ':' || s.status, ' ') FROM suites s
                        WHERE s.run_id = r.id) AS suite_list
           FROM runs r ORDER BY r.id DESC LIMIT ?""", (limit,)).fetchall()


def _flag(value: object) -> int | None:
    return None if value is None else int(bool(value))
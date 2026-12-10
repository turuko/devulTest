"""start_run: a project's suites, run on this machine at a commit that exists on GitHub, in a
checkout the coordinator owns - one at a time - and indexed as any push is. Agents need no Godot,
no git and no GitHub credentials (60, 61)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
import io
from pathlib import Path

from .. import __version__, config, push, remote
from ..errors import EXIT_SETUP, Refused
from . import intake, store
from .settings import Settings

REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
SUITE = re.compile(r"^[A-Za-z0-9_-]+$")
PARAM = re.compile(r"^[A-Za-z0-9_]+=\S{0,200}$")
KIT = re.compile(r'VERSION\s*:?=\s*"([^"]+)"')
QUEUE_MAX = 5
GIT_TIMEOUT = 600
IMPORT_TIMEOUT = 900
RUN_TIMEOUT = 3600
RUNNER = [sys.executable, "-m", "devultest.cli"]       # this coordinator's own runner
WAKE = threading.Event()
FETCH_EVERY = 60.0               # seconds - reads of the checkout never fetch more often than this
_fetched: dict[str, float] = {}
GIT_LOCK = threading.Lock()      # one git command at a time in a checkout: runs and skill reads share it


# --- asking ----------------------------------------------------------------------------------------

def request(db, settings: Settings, project: str, ref: str, suites: list[str], params: list[str],
            requested_by: str) -> dict:
    if project not in settings.projects:
        raise Refused(f"this coordinator does not run '{project}' - its config has no [projects.{project}]")
    if not REF.match(ref) or ".." in ref:
        raise Refused(f"'{ref}' is not a branch, tag or commit")
    bad = [s for s in suites if not SUITE.match(s)] + [p for p in params if not PARAM.match(p)]
    if bad:
        raise Refused(f"not a suite name or NAME=VALUE: {', '.join(bad)}")
    waiting = db.execute("SELECT count(*) FROM requests WHERE status IN ('queued', 'running')").fetchone()[0]
    if waiting >= QUEUE_MAX:
        raise Refused(f"{waiting} runs are queued or running - the most this machine takes; ask again later")
    request_id = db.execute(
        """INSERT INTO requests (project, ref, suites, params, requested_by, status, created)
           VALUES (?, ?, ?, ?, ?, 'queued', ?)""",
        (project, ref, json.dumps(suites), json.dumps(params), requested_by, store.now())).lastrowid
    WAKE.set()
    return {"request": request_id, "status": "queued", "ahead": waiting}


def status(db, settings: Settings, request_id: int, tail: int = 40) -> dict:
    row = db.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        raise Refused(f"no run request #{request_id}")
    out = {**dict(row), "suites": json.loads(row["suites"]), "params": json.loads(row["params"])}
    out["request"] = out.pop("id")
    if row["status"] == "queued":
        out["ahead"] = db.execute("""SELECT count(*) FROM requests WHERE status IN ('queued', 'running')
                                     AND id < ?""", (request_id,)).fetchone()[0]
    if row["status"] in ("failed", "refused", "interrupted"):
        log = _log_path(settings, request_id)
        if log.is_file():
            out["log_tail"] = log.read_text(encoding="utf-8", errors="replace").splitlines()[-tail:]
    return out


def recent(db, limit: int) -> list:
    return db.execute("SELECT * FROM requests ORDER BY id DESC LIMIT ?", (limit,)).fetchall()


# --- doing -----------------------------------------------------------------------------------------

class Worker(threading.Thread):
    """Takes queued requests one at a time, in order. A request left running by a restart is marked
    interrupted when the worker starts."""

    def __init__(self, settings: Settings):
        super().__init__(name="devultest-runs", daemon=True)
        self.settings = settings

    def run(self) -> None:
        with store.connect(self.settings.database) as db:
            db.execute("""UPDATE requests SET status = 'interrupted', ended = ?,
                          reason = 'the coordinator restarted while it ran' WHERE status = 'running'""",
                       (store.now(),))
        while True:
            try:
                job = self._next()
                if job is None:
                    WAKE.wait(5)
                    WAKE.clear()
                    continue
                self._do(job)
            except Exception:                                   # never let the worker die
                traceback.print_exc()
                time.sleep(5)

    def _next(self) -> dict | None:
        with store.connect(self.settings.database) as db:
            row = db.execute("SELECT * FROM requests WHERE status = 'queued' ORDER BY id LIMIT 1").fetchone()
            if row is None:
                return None
            db.execute("UPDATE requests SET status = 'running', started = ? WHERE id = ?",
                       (store.now(), row["id"]))
            return dict(row)

    def _do(self, job: dict) -> None:
        log_path = _log_path(self.settings, job["id"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        sha = run_id = code = None
        with log_path.open("w", encoding="utf-8") as log:
            try:
                root, sha = self._checkout(job, log)
                run_id, code = self._run(job, root, log)
                folder = config.load_project(root).results / run_id
                body = push.pack(folder, {"source": "agent", "runner": __version__,
                                          "requested_by": job["requested_by"], "request": job["id"]})
                intake.store_push(self.settings, body, job["requested_by"])
                self._finish(job, "done", sha, run_id, code, "")
            except Refused as e:
                print(f"refused: {e}", file=log)
                self._finish(job, "refused", sha, run_id, code, str(e))
            except Exception as e:
                traceback.print_exc(file=log)
                self._finish(job, "failed", sha, run_id, code, f"{type(e).__name__}: {e}")

    def _checkout(self, job: dict, log) -> tuple[Path, str]:
        """The project's one checkout, at the requested commit, cleaned as CI cleans: everything
        but the import cache and the results."""
        project = self.settings.projects.get(job["project"])
        if project is None:
            raise Refused(f"this coordinator no longer runs '{job['project']}'")
        ref = job["ref"]
        with GIT_LOCK:
            root = ensure_checkout(self.settings, project, log)
            _git(project, ["fetch", "--prune", "--tags", "--force", "origin"], root, log)
            for candidate, branch in ((f"refs/remotes/origin/{ref}", ref), (f"refs/tags/{ref}", None),
                                      (ref, None)):
                sha = _git(project, ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"], root, log,
                           check=False)
                if sha:
                    break
            else:
                raise Refused(f"'{ref}' is not a branch, tag or commit of {project.repository}")
            if branch:          # a local branch of the same name, as CI's checkout makes - history's lines
                _git(project, ["checkout", "--force", "-B", branch, sha], root, log)
            else:
                _git(project, ["checkout", "--force", "--detach", sha], root, log)
            _git(project, ["clean", "-ffdx", "-e", "/.godot/", "-e", "/.devultest/"], root, log)

        found = KIT.search((root / "addons" / "devultest" / "devul_version.gd").read_text(encoding="utf-8")) \
            if (root / "addons" / "devultest" / "devul_version.gd").is_file() else None
        kit = found.group(1) if found else None
        if kit is None or kit.split(".")[:2] != __version__.split(".")[:2]:
            raise Refused(f"{ref} ({sha[:7]}) carries the kit {kit or 'not at all'}; this coordinator is "
                          f"{__version__} and runs kit {'.'.join(__version__.split('.')[:2])}.x")
        return root, sha

    def _run(self, job: dict, root: Path, log) -> tuple[str, int]:
        env = {k: v for k, v in os.environ.items() if k not in (remote.URL_ENV, remote.TOKEN_ENV)}
        env.update(CI="true", GIT_TERMINAL_PROMPT="0")          # strict off, as under CI
        latest = config.load_project(root).results / "latest"
        before = latest.read_text(encoding="utf-8").strip() if latest.is_file() else None
        for args, timeout in ((["import"], IMPORT_TIMEOUT),
                              (["run", *json.loads(job["suites"]),
                                *[x for p in json.loads(job["params"]) for x in ("--param", p)]], RUN_TIMEOUT)):
            print(f"$ devultest {' '.join(args)}", file=log, flush=True)
            done = subprocess.run(RUNNER + args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT,
                                  timeout=timeout)
            if done.returncode == EXIT_SETUP or (args[0] == "import" and done.returncode != 0):
                raise RuntimeError(f"devultest {args[0]} stopped with exit {done.returncode} - see the log")
        run_id = latest.read_text(encoding="utf-8").strip() if latest.is_file() else None
        if not run_id or run_id == before:
            raise RuntimeError("devultest run finished without writing a run")
        return run_id, done.returncode

    def _finish(self, job: dict, status: str, sha: str | None, run_id: str | None, code: int | None,
                reason: str) -> None:
        with store.connect(self.settings.database) as db:
            db.execute("""UPDATE requests SET status = ?, ended = ?, commit_sha = ?, run = ?, exit = ?,
                          reason = ? WHERE id = ?""",
                       (status, store.now(), sha, run_id, code, reason or None, job["id"]))


def ensure_checkout(settings: Settings, project, log) -> Path:
    """The project's one checkout - cloned the first time anything needs it. Hold GIT_LOCK."""
    root = settings.database.parent / "checkouts" / project.name
    if not (root / ".git").is_dir():
        root.parent.mkdir(parents=True, exist_ok=True)
        _git(project, ["clone", "--no-checkout", project.repository, str(root)], root.parent, log)
    return root


def fetch_if_stale(project, root: Path, log) -> None:
    """Fetches unless the last fetch was under a minute ago. Hold GIT_LOCK."""
    if time.monotonic() - _fetched.get(project.name, float("-inf")) > FETCH_EVERY:
        _git(project, ["fetch", "--prune", "--tags", "--force", "origin"], root, log)
        _fetched[project.name] = time.monotonic()


def _resolve(project, root: Path, ref: str, log) -> str:
    if not REF.match(ref) or ".." in ref:
        raise Refused(f"'{ref}' is not a branch, tag or commit")
    for candidate in (f"refs/remotes/origin/{ref}", f"refs/tags/{ref}", ref):
        sha = _git(project, ["rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"], root, log, check=False)
        if sha:
            return sha
    raise Refused(f"'{ref}' is not a branch, tag or commit of {project.repository}")


def commit(settings: Settings, project_name: str, ref: str, path: str | None = None,
           max_lines: int = 400) -> dict:
    """A commit as the coordinator's checkout has it: message, parents, author date, and the files
    it changed with lines added and removed - with `path`, that file's diff in it."""
    project = settings.projects.get(project_name)
    if project is None:
        raise Refused(f"this coordinator has no checkout of '{project_name}'")
    if path is not None and (not path or path.startswith(("-", "/")) or ".." in path.split("/")):
        raise Refused(f"'{path}' is not a path inside the project")
    log = io.StringIO()
    with GIT_LOCK:
        root = ensure_checkout(settings, project, log)
        fetch_if_stale(project, root, log)
        sha = _resolve(project, root, ref, log)
        head = _git(project, ["show", "-s", "--format=%H%x00%P%x00%an%x00%aI%x00%s%x00%b", sha], root, log)
        numstat = _git(project, ["show", "--numstat", "--format=", sha], root, log)
        patch = _git(project, ["show", "--format=", sha, "--", path], root, log) if path else None
    fields = head.split("\x00") + [""] * 6
    files = []
    for line in numstat.splitlines():
        added, removed, name = line.split("\t", 2)
        files.append({"path": name, "added": None if added == "-" else int(added),
                      "removed": None if removed == "-" else int(removed)})
    out = {"commit": fields[0], "short": fields[0][:7], "parents": fields[1].split(), "author": fields[2],
           "date": fields[3], "subject": fields[4], "body": fields[5].strip(), "files": files[:300],
           "files_total": len(files)}
    if path:
        lines = patch.splitlines()
        out.update(path=path, patch=lines[:max_lines], patch_lines=len(lines))
    return out


def commit_exists(settings: Settings, project_name: str, ref: str) -> bool:
    project = settings.projects.get(project_name)
    if project is None or not REF.match(ref):
        return False
    log = io.StringIO()
    with GIT_LOCK:
        root = ensure_checkout(settings, project, log)
        fetch_if_stale(project, root, log)
        return bool(_git(project, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], root, log, check=False))


def _git(project, args: list[str], cwd: Path, log, check: bool = True) -> str:
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0",
               GIT_SSH_COMMAND=f"ssh -i {project.deploy_key} -o IdentitiesOnly=yes "
                               "-o StrictHostKeyChecking=accept-new")
    print(f"$ git {' '.join(args)}", file=log, flush=True)
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=GIT_TIMEOUT)
    log.write(done.stderr)
    if check and done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed (exit {done.returncode}) - see the log")
    return done.stdout.strip() if done.returncode == 0 else ""


def _log_path(settings: Settings, request_id: int) -> Path:
    return settings.database.parent / "requests" / f"{request_id}.log"
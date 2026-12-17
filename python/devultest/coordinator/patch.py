"""Patches (4c step 2c-2, decisions 138, 153, 165, 167): what an agent changed in its worktree, taken
by the coordinator without running git there. The agent can write the worktree's `.git` file, so git
run there could be pointed at a repository whose config runs the agent's command; instead a walk that
never follows a link compares every file with the item's commit as the coordinator's own checkout
lists it. A patch is the bytes of each changed file, kept in the database; a patched run rebuilds the
tree from the coordinator's commit plus those bytes (runbox). A protected path - the baselines,
`.github/`, the kit, the project file, Claude Code's own config - refuses the patch whole, whatever
the unit's mounts already did."""
from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import os
import stat
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from ..errors import Refused
from . import runs, store

MAX_FILES = 200
MAX_BYTES = 1 << 20              # of changed content, all files together
MAX_DEPTH = 48
MAX_ENTRIES = 200_000            # what one walk looks at before it gives up
TESTS_PER_LEASE = 3              # unless the lease's skill has its own (186)
SCOPES = ("fix_code", "fix_test")
REVIEW = "review"                # a reviewer's probe: the suites folder only, never the fix's own files (195)
STRIPPED = (".claude", ".mcp.json", ".codex", ".agents")   # what the repository carries that may run: never in a worktree
ALWAYS = (".github", "addons/devultest", "devultest.toml", *STRIPPED)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass(frozen=True)
class Change:
    path: str
    kind: str                    # added | modified | mode | deleted
    mode: str | None             # 100644 | 100755; None when deleted
    data: bytes | None


def protected(project, checkout: Path, sha: str) -> list[str]:
    """The paths no patch may touch: the commit's own baselines folder (from its devultest.toml, read
    from the coordinator's objects, never the worktree) and those every project has."""
    baselines = _paths(project, checkout, sha).get("baselines")
    return ([str(baselines).strip("/")] if baselines else []) + list(ALWAYS)


def rules(project, checkout: Path, sha: str, scope: str | None,
          base: list[Change] | None = None) -> tuple[list[str], str | None]:
    """What a lease's patch may not touch, and the one folder it must stay inside, if any (176): a
    code fix never the suites folder, a test fix only it - on top of the protected paths. A
    reviewer's probe (195) only the suites folder, and never a path the fix's patch (`base`) changed."""
    guarded = protected(project, checkout, sha)
    if scope not in SCOPES and scope != REVIEW:
        return guarded, None
    suites = str(_paths(project, checkout, sha).get("suites") or "").strip("/")
    if not suites:
        raise Refused(f"{sha[:7]}'s devultest.toml names no [paths] suites - a fix's scope cannot be told")
    if scope == REVIEW:
        return guarded + sorted({c.path for c in base or []}), suites
    return (guarded + [suites], None) if scope == "fix_code" else (guarded, suites)


def for_lease(db, project, checkout: Path, lease) -> tuple[list[str], str | None, list[Change] | None]:
    """A lease's rules and the patch its worktree began with (a reviewer's: the fix's), if any."""
    base = load(db, lease["base_patch_id"])[1] if lease["base_patch_id"] else None
    guarded, inside = rules(project, checkout, lease["commit_sha"], lease["scope"], base)
    return guarded, inside, base


def outside(checkout: Path, sha: str, inside: str) -> list[str]:
    """For deny rules: every entry of the commit beside the path down to `inside` - what a lease
    kept inside it may not edit. A file it adds elsewhere is caught when its patch is taken."""
    with runs.GIT_LOCK:
        listing = _listing(checkout, sha)
    parts, out = inside.split("/"), []
    for depth, part in enumerate(parts):
        prefix = "/".join(parts[:depth])
        under = [p[len(prefix) + 1:] if prefix else p for p in listing if not prefix or p.startswith(prefix + "/")]
        out += sorted({(f"{prefix}/" if prefix else "") + p.split("/")[0] for p in under if p.split("/")[0] != part})
    return out


def capture(checkout: Path, sha: str, worktree: Path, guarded: list[str], inside: str | None = None,
            base: list[Change] | None = None) -> list[Change]:
    """Every difference between the worktree and the commit - less what `base` (the patch the
    worktree began with) already holds, unchanged. Refused - with the reason, for the agent - for a
    link or anything not a file, a protected path, a path outside `inside` when it is given, a path
    of `base` changed again, or past the limits."""
    with runs.GIT_LOCK:
        listing = _listing(checkout, sha)
    algo = "sha256" if any(len(oid) == 64 for _, oid, _ in listing.values()) else "sha1"
    changes: list[Change] = []
    seen: set[str] = set()
    total = entries = 0
    try:
        top = os.open(worktree, DIR_FLAGS)
    except OSError as e:
        raise Refused(f"the worktree cannot be read: {e.strerror}") from None
    stack = [(top, "", 0)]
    try:
        while stack:
            fd, prefix, depth = stack.pop()
            try:
                for name in sorted(os.listdir(fd)):
                    entries += 1
                    if entries > MAX_ENTRIES:
                        raise Refused(f"the worktree holds more than {MAX_ENTRIES} entries")
                    rel = prefix + name
                    if rel == ".git":                       # its link to the checkout: never read
                        continue
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if stat.S_ISDIR(st.st_mode):
                        if depth + 1 > MAX_DEPTH:
                            raise Refused(f"{rel}: folders nested deeper than {MAX_DEPTH}")
                        stack.append((os.open(name, DIR_FLAGS, dir_fd=fd), rel + "/", depth + 1))
                        continue
                    seen.add(rel)
                    old = listing.get(rel)
                    if stat.S_ISLNK(st.st_mode):
                        target = os.readlink(name, dir_fd=fd).encode("utf-8", "surrogateescape")
                        if old and old[0] == "120000" and _blob(target, algo) == old[1]:
                            continue
                        raise Refused(f"{rel}: a link - a patch carries files only")
                    if not stat.S_ISREG(st.st_mode):
                        raise Refused(f"{rel}: not a file")
                    mode = "100755" if st.st_mode & 0o100 else "100644"
                    same_size = old is not None and old[0] in ("100644", "100755") and old[2] == st.st_size
                    if not same_size and st.st_size > MAX_BYTES - total:
                        raise Refused(f"{rel}: {st.st_size} bytes - a patch carries at most {MAX_BYTES} in all")
                    data = _read(fd, name, st.st_size if same_size else MAX_BYTES - total)
                    if same_size and old is not None and _blob(data, algo) == old[1]:
                        if old[0] == mode:
                            continue
                        changes.append(Change(rel, "mode", mode, data))
                    else:
                        changes.append(Change(rel, "modified" if old else "added", mode, data))
                    total += len(data)
                    if total > MAX_BYTES or len(changes) > MAX_FILES:
                        raise Refused(f"the patch is past its limits ({MAX_FILES} files, {MAX_BYTES} bytes)")
            finally:
                os.close(fd)
    finally:
        for fd, _, _ in stack:
            os.close(fd)
    for path, (mode, _, _) in sorted(listing.items()):
        stripped = any(path == p or path.startswith(p + "/") for p in STRIPPED)     # the coordinator removed it
        if mode != "160000" and path not in seen and not stripped:
            changes.append(Change(path, "deleted", None, None))
    if len(changes) > MAX_FILES:
        raise Refused(f"the patch is past its limits ({MAX_FILES} files, {MAX_BYTES} bytes)")
    if base:                                  # what the worktree began with is not this lease's change
        undone = sorted({c.path for c in base} - {c.path for c in changes})
        if undone:
            raise Refused(f"the fix's own changes were undone: {', '.join(undone[:5])} - a probe adds beside the fix")
        held = {(c.path, c.mode, c.data) for c in base}
        changes = [c for c in changes if (c.path, c.mode, c.data) not in held]
    hit = sorted({c.path for c in changes for p in guarded if c.path == p or c.path.startswith(p + "/")})
    if hit:
        raise Refused(f"the patch touches protected paths: {', '.join(hit[:5])}")
    if inside is not None:
        out = sorted(c.path for c in changes if not c.path.startswith(inside.rstrip("/") + "/"))
        if out:
            raise Refused(f"the patch changes paths outside {inside}, the only folder this fix may change: "
                          f"{', '.join(out[:5])}")
    return changes


def digest(changes: list[Change]) -> str:
    canon = [[c.path, c.mode, hashlib.sha256(c.data).hexdigest() if c.data is not None else None]
             for c in sorted(changes, key=lambda c: c.path)]
    return hashlib.sha256(json.dumps(canon).encode()).hexdigest()[:16]


def summary(changes: list[Change]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for c in changes:
        out.setdefault(c.kind, []).append(c.path)
    return out


def save(db, lease_id: int, project: str, sha: str, kind: str, changes: list[Change]) -> dict:
    body = gzip.compress(json.dumps({"files": [
        {"path": c.path, "kind": c.kind, "mode": c.mode,
         "data": base64.b64encode(c.data).decode() if c.data is not None else None} for c in changes]}).encode())
    found = {"hash": digest(changes), "files": len(changes), "bytes": sum(len(c.data or b"") for c in changes),
             "summary": summary(changes)}
    found["patch"] = store.inserted(db.execute(
        """INSERT INTO patches (lease_id, project, commit_sha, kind, hash, files, bytes, summary, body, created)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (lease_id, project, sha, kind, found["hash"], found["files"], found["bytes"],
         json.dumps(found["summary"]), body, store.now())))
    return found


def load(db, patch_id: int) -> tuple[dict, list[Change]]:
    row = db.execute("SELECT * FROM patches WHERE id = ?", (patch_id,)).fetchone()
    if row is None:
        raise Refused(f"no patch #{patch_id}")
    files = json.loads(gzip.decompress(row["body"]))["files"]
    return dict(row), [Change(f["path"], f["kind"], f["mode"],
                              base64.b64decode(f["data"]) if f["data"] is not None else None) for f in files]


def apply(tree: Path, changes: list[Change]) -> None:
    """The patch written into a box's fresh tree - the coordinator's own commit - never through a
    link the commit carries."""
    for c in changes:
        parts = c.path.split("/")
        if not c.path or c.path.startswith("/") or any(p in ("", ".", "..") for p in parts):
            raise Refused(f"'{c.path}' is not a path inside the project")
        folder = tree
        for part in parts[:-1]:
            folder = folder / part
            if os.path.lexists(folder):
                if not stat.S_ISDIR(os.lstat(folder).st_mode):
                    raise Refused(f"{c.path}: {folder.relative_to(tree)} is not a folder in the commit")
            elif c.data is not None:
                folder.mkdir()
        target = tree / c.path
        if os.path.lexists(target):
            if stat.S_ISDIR(os.lstat(target).st_mode):
                raise Refused(f"{c.path}: a folder in the commit")
            os.unlink(target)
        if c.data is None:
            continue
        fd = os.open(target, WRITE_FLAGS, 0o770 if c.mode == "100755" else 0o660)
        with os.fdopen(fd, "wb") as f:
            f.write(c.data)


def test(db, settings, leases: Path, token_name: str, suites: list[str], params: list[str],
         over: str = "fix") -> dict:
    """test_patch (139, 154): the calling lease's worktree as it is now, taken as a patch and run
    over its commit in the run sandbox - the same queue as start_run, kept as source `patch`, never
    history's. Only a lease whose work edits; three a lease unless its skill says otherwise. A
    reviewer's (195): its probe over the fix (`over` fix - commit, fix, probe) or over the commit
    alone (`over` commit - commit and probe), to show the probe tells fixed from broken."""
    lease = db.execute("SELECT * FROM leases WHERE token_name = ? AND status IN ('starting', 'running')",
                       (token_name,)).fetchone()
    if lease is None:
        raise Refused("test_patch is for an agent's lease, and this token holds none")
    if not lease["edits"] or not lease["commit_sha"]:
        raise Refused(f"lease {lease['id']}'s work makes no edits - there is nothing to test")
    allowed = lease["test_runs"] or TESTS_PER_LEASE
    used = db.execute("SELECT count(*) FROM requests WHERE lease_id = ?", (lease["id"],)).fetchone()[0]
    if used >= allowed:
        raise Refused(f"lease {lease['id']} has used its {allowed} patch runs")
    project = settings.projects.get(lease["project"])
    if project is None:
        raise Refused(f"this coordinator no longer runs '{lease['project']}'")
    with runs.GIT_LOCK:
        checkout = runs.ensure_checkout(settings, project, io.StringIO())
    if over not in ("fix", "commit"):
        raise Refused("over is 'fix' or 'commit'")
    guarded, inside, base = for_lease(db, project, checkout, lease)
    changes = capture(checkout, lease["commit_sha"], leases / str(lease["id"]) / "worktree", guarded, inside, base)
    if base is not None and over == "fix":
        changes = base + changes              # the fix, then the probe beside it - never on its paths
    elif base is None and over == "commit":
        raise Refused("over 'commit' is for a reviewer's probe - this lease began from no fix")
    if not changes:
        raise Refused(f"the worktree is unchanged from {lease['commit_sha'][:7]} - nothing to test")
    found = save(db, lease["id"], lease["project"], lease["commit_sha"],
                 "test-commit" if over == "commit" and base is not None else "test", changes)
    asked = runs.request(db, settings, lease["project"], lease["commit_sha"], suites, params, token_name,
                         patch_id=found["patch"], lease_id=lease["id"])
    return {**asked, **found, "runs_left": allowed - used - 1}


# --- pieces -----------------------------------------------------------------------------------------

def _paths(project, checkout: Path, sha: str) -> dict:
    """The commit's own devultest.toml [paths], read from the coordinator's objects."""
    with runs.GIT_LOCK:
        text = runs._git(project, ["show", f"{sha}:devultest.toml"], checkout, io.StringIO(), check=False)
    try:
        paths = tomllib.loads(text).get("paths", {}) if text else {}
    except tomllib.TOMLDecodeError:
        paths = {}
    return paths if isinstance(paths, dict) else {}


def _listing(checkout: Path, sha: str) -> dict[str, tuple[str, str, int]]:
    """The commit's files from the coordinator's own checkout: path -> (mode, object id, size)."""
    done = subprocess.run(["git", "-C", str(checkout), "ls-tree", "-r", "-l", "-z", "--full-tree", sha],
                          capture_output=True, timeout=runs.GIT_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    if done.returncode != 0:
        raise RuntimeError(f"git ls-tree {sha[:7]} failed: {done.stderr.decode(errors='replace').strip()[-300:]}")
    out: dict[str, tuple[str, str, int]] = {}
    for record in done.stdout.split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, _, oid, size = meta.decode().split()
        out[path.decode("utf-8", "surrogateescape")] = (mode, oid, -1 if size == "-" else int(size))
    return out


def _blob(data: bytes, algo: str) -> str:
    return hashlib.new(algo, b"blob %d\0" % len(data) + data).hexdigest()


def _read(dir_fd: int, name: str, limit: int) -> bytes:
    fd = os.open(name, FILE_FLAGS, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused(f"{name}: not a file")
        with os.fdopen(os.dup(fd), "rb") as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise Refused(f"{name}: changed while it was read, or past the patch's limits")
    return data
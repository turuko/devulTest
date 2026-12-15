"""The run sandbox (4c step 2c-1, decisions 164, 166): every Godot run the coordinator makes - a
`start_run`, and from 2c-2 an agent's patch - runs in `devultest-run@<box>`, a user of its own with
no network, seeing only its box; never as `devul`, who can read the database and the App's key.

A box: `tree/` the commit, written from the coordinator's own object store (no `.git`), with a copy
of the project's `.godot` cache; `private/` its spec and machine file, read-only to the unit;
`home/`. The unit's steps are `devultest import` and `devultest run`; when it has stopped, root has
taken the box back (`ExecStopPost`), and the coordinator reads what it needs as hostile input and
removes the rest. The cache is refreshed only from runs of commits on the default branch, so no
run can leave anything for a later one."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from .. import config, run as runner
from ..errors import EXIT_SETUP, Refused, SetupError
from . import agents, runs, untrusted
from .settings import Settings

UNIT = "devultest-run@{}.service"
TEMPLATE = "devultest-run@.service"
RUNNER = [sys.executable, "-I", "-m", "devultest.cli"]     # the runner, as the unit starts it
STEPS_TIMEOUT = 1500             # seconds for import and run together; the unit's RuntimeMaxSec is 1800
WAIT_MARGIN = 360                # past the steps' limit: the unit's own limit, and its stop
RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")
LOG_KEEP = 1 << 20               # the end of a box's log kept in the request's log


@dataclass(frozen=True)
class Box:
    id: str
    root: Path
    results: Path                # fixed before the run, from the commit's own devultest.toml

    @property
    def tree(self) -> Path:
        return self.root / "tree"

    @property
    def private(self) -> Path:
        return self.root / "private"


def boxes(settings: Settings) -> Path:
    return settings.database.parent / "runbox"


def cache(settings: Settings, project_name: str) -> Path:
    return settings.database.parent / "godot-cache" / project_name


def prepare(settings: Settings, project, checkout: Path, sha: str, facts: dict, steps: list[list[str]],
            box_id: str, extra: dict | None = None) -> Box:
    """A box ready for its unit: the tree at `sha`, the cache, the spec (with `extra` added - the
    sandbox check's probe). Holds GIT_LOCK while git writes the tree."""
    root = boxes(settings) / box_id
    if os.path.lexists(root):
        untrusted.remove_tree(root)
    for folder in (root, root / "private", root / "home"):
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o2750 if folder.name == "private" else 0o2770)
    tree = root / "tree"
    with runs.GIT_LOCK:
        _materialize(checkout, sha, tree, boxes(settings) / f".index-{box_id}")
    try:
        results = config.load_project(tree).results
    except SetupError as e:
        raise Refused(f"{sha[:7]}: {e}") from None
    if not str(results.resolve()).startswith(str(tree.resolve()) + os.sep):
        raise Refused(f"{sha[:7]}: its results folder is outside the project")
    seed, cached = checkout / ".godot", cache(settings, project.name)
    if not cached.is_dir() and seed.is_dir():       # once: the import start_run used to keep in the checkout
        _replace(seed, cached)
    if cached.is_dir():
        shutil.copytree(cached, tree / ".godot", symlinks=True, dirs_exist_ok=True)
    _open_to_group(tree)
    machine = config.machine_file_path()
    if not machine.is_file():
        raise Refused(f"no machine file at {machine} for the coordinator's runs")
    shutil.copyfile(machine, root / "private" / "machine.toml")
    os.chmod(root / "private" / "machine.toml", 0o640)
    agents._write(root / "private" / "spec.json", json.dumps({
        "steps": steps, "cwd": str(tree), "timeout": STEPS_TIMEOUT,
        "env": {"CI": "true", "HOME": str(root / "home"), "GIT_TERMINAL_PROMPT": "0",
                config.MACHINE_ENV: str(root / "private" / "machine.toml"), runner.GIT_ENV: json.dumps(facts)},
        **(extra or {})}), 0o640)
    return Box(box_id, root, Path(results))


def execute(settings: Settings, box: Box) -> None:
    """Starts the box's unit and waits for it to stop - its own limit, or ours past it."""
    required = settings.fleet.require_sandbox_check if settings.fleet is not None else True
    if required:
        from . import sandbox                       # sandbox uses this module; asked as each run starts
        ok, why = sandbox.passed(settings, sandbox.RUN_KEY, sandbox.RUN)
        if not ok:
            raise Refused(why)
    agents._systemctl("start", UNIT.format(box.id))
    deadline = time.monotonic() + STEPS_TIMEOUT + WAIT_MARGIN
    stopped = False
    time.sleep(0.5)
    while state(box.id) not in ("inactive", "failed"):
        if time.monotonic() > deadline and not stopped:
            agents._systemctl("stop", UNIT.format(box.id), check=False)
            stopped = True
        time.sleep(1)


def state(box_id: str) -> str:
    done = agents._systemctl("show", "-p", "ActiveState", "--value", UNIT.format(box_id), check=False)
    return done.stdout.strip()


def log_of(box: Box) -> str:
    return untrusted.tail_text(box.root / "log.txt", LOG_KEEP)


def collect(box: Box) -> tuple[str, int, Path]:
    """The run the box made - its id, the runner's exit code and its folder - read as hostile
    input: a link anywhere on the way, a forged `latest`, a missing step, and there is no run."""
    ended = untrusted.read_json(box.root / "exit.json", 1 << 16) or {}
    codes = [c if isinstance(c, int) else None for c in (ended.get("codes") or [])][:2]
    if ended.get("timed_out"):
        raise RuntimeError("the run passed its time limit - see the log")
    if not codes or codes[0] != 0:
        raise RuntimeError(f"devultest import stopped with exit {codes[0] if codes else None} - see the log")
    if len(codes) < 2 or codes[1] is None or codes[1] == EXIT_SETUP:
        raise RuntimeError(f"devultest run stopped with exit {codes[1] if len(codes) > 1 else None} - see the log")
    if not untrusted.plain_folder(box.tree, box.results):
        raise RuntimeError("the run's results folder is not a plain folder of its tree")
    run_id = (untrusted.read_text(box.results / "latest", 256) or "").strip()
    if not RUN_ID.match(run_id) or ".." in run_id:
        raise RuntimeError("devultest run finished without writing a run")
    folder = box.results / run_id
    if not untrusted.plain_folder(box.tree, folder):
        raise RuntimeError(f"the run's folder {run_id} is not a plain folder of its tree")
    return run_id, codes[1], folder


def refresh_cache(settings: Settings, project_name: str, box: Box) -> bool:
    """The box's `.godot` becomes the project's cache - only for a commit on the default branch."""
    folder = box.tree / ".godot"
    if not untrusted.plain_folder(box.tree, folder):
        return False
    try:
        _replace(folder, cache(settings, project_name))
    except OSError as e:                            # the old cache stays; the run itself stands
        print(f"runbox: the cache was not refreshed from box {box.id}: {e}", flush=True)
        return False
    return True


def cleanup(box: Box) -> list[str]:
    return untrusted.remove_tree(box.root)


# --- pieces -----------------------------------------------------------------------------------------

def _materialize(checkout: Path, sha: str, tree: Path, index: Path) -> None:
    """The commit's files into a new folder, as a checkout writes them - through a throwaway index,
    so the coordinator's checkout and its working tree are untouched, and no `.git` comes along."""
    env = {**os.environ, "GIT_INDEX_FILE": str(index), "GIT_TERMINAL_PROMPT": "0"}
    git = ["git", "--git-dir", str(checkout / ".git"), "--work-tree", str(tree), "-c", "core.symlinks=true"]
    tree.mkdir()
    try:
        for args in (["read-tree", sha], ["checkout-index", "--all", "--force"]):
            done = subprocess.run(git + args, env=env, capture_output=True, text=True, timeout=runs.GIT_TIMEOUT)
            if done.returncode != 0:
                raise RuntimeError(f"git {args[0]} {sha[:7]} failed: {done.stderr.strip()[-300:]}")
    finally:
        index.unlink(missing_ok=True)


def _open_to_group(tree: Path) -> None:
    """Folders 2770 and files 660 (770 if executable): the run's user writes through the group."""
    for folder, dirs, files in os.walk(tree):
        os.chmod(folder, 0o2770)
        for name in files:
            path = os.path.join(folder, name)
            mode = os.lstat(path).st_mode
            if not os.path.islink(path):
                os.chmod(path, 0o660 | (0o110 if mode & 0o100 else 0))


def _replace(source: Path, target: Path) -> None:
    """`target` becomes a copy of `source`, whole or not at all."""
    fresh, old = target.with_name(target.name + ".new"), target.with_name(target.name + ".old")
    for leftover in (fresh, old):
        untrusted.remove_tree(leftover)
    fresh.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(source, fresh, symlinks=True)
    if target.exists():
        target.rename(old)
    fresh.rename(target)
    untrusted.remove_tree(old)
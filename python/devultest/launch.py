"""Starts Godot for one suite and waits for it, with a timeout that kills it - and anything it
started - if it runs over."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from collections.abc import Sequence
from .config import Project, Suite
from .config import Suite
from .errors import SetupError


@dataclass(frozen=True)
class Launched:
    command: list[str]
    exit_code: int
    duration: float
    timed_out: bool


ENTRY = "res://addons/devultest/devul_entry.tscn"


def command_for(godot: Path, project: Project, suite: Suite, results_file: Path,
                params: Sequence[str] = ()) -> list[str]:
    command = [str(godot), "--headless", *project.engine_args, "--path", str(project.root),
               ENTRY, "--", "--devul-suite", suite.path, "--devul-results", str(results_file)]
    if suite.fixture:
        command += ["--devul-fixture", project.fixtures[suite.fixture]]
    if project.adapter:
        command += ["--devul-adapter", project.adapter]
    for p in params:
        command += ["--devul-param", p]
    return command


def import_command(godot: Path, root: Path) -> list[str]:
    """Godot's editor, headless: imports every resource and builds the class cache, then quits."""
    return [str(godot), "--headless", "--path", str(root), "--import"]


def require_imported(root: Path) -> None:
    """A fresh checkout has no .godot folder - no imported resources and no class cache, so no
    class_name resolves. Say so plainly rather than let every suite fail on it."""
    if not (root / ".godot").is_dir():
        raise SetupError(f"{root} has never been imported - run devultest import first")


## The editor's own report as it shuts down headless - not a problem with the project.
IMPORT_NOISE = ("leaked at exit",)


def import_problems(root: Path, log_text: str) -> list[str]:
    """What makes an import incomplete: no UID cache, or an error in Godot's log - every SCRIPT ERROR
    and ERROR line but the editor's leak report at exit. Godot exits 0 through all of them."""
    problems = [line.strip() for line in log_text.splitlines()
                if line.startswith(("SCRIPT ERROR", "ERROR:"))
                and not any(noise in line for noise in IMPORT_NOISE)]
    if not (root / ".godot" / "uid_cache.bin").is_file():
        problems.insert(0, "no .godot/uid_cache.bin - the editor never finished its scan, "
                           "so no uid:// path resolves")
    return problems


def launch(command: list[str], timeout: float, log_file: Path) -> Launched:
    started = time.monotonic()
    extra = {} if os.name == "nt" else {"start_new_session": True}
    with log_file.open("wb") as log:
        try:
            process = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, **extra)
        except OSError as e:
            raise SetupError(f"cannot start {command[0]}: {e}") from e
        try:
            code = process.wait(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            code = process.wait()
            timed_out = True
    return Launched(command, code, time.monotonic() - started, timed_out)


def _kill_tree(process: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(process.pid)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        os.killpg(process.pid, signal.SIGKILL)
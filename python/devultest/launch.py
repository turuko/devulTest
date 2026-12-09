"""Starts Godot for one suite and waits for it, with a timeout that kills it - and anything it
started - if it runs over."""
from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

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
                params: list[str] = ()) -> list[str]:
    command = [str(godot), "--headless", "--path", str(project.root), ENTRY, "--",
               "--devul-suite", suite.path, "--devul-results", str(results_file)]
    if suite.fixture:
        command += ["--devul-fixture", project.fixtures[suite.fixture]]
    if project.adapter:
        command += ["--devul-adapter", project.adapter]
    for p in params:
        command += ["--devul-param", p]
    return command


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
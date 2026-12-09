"""Which suites a project has. Godot is asked - every folder directly under the suites path with
a suite.gd, and what it declares - and the answer is kept until a test file or the kit changes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import __version__, launch, sync
from .config import MachineFile, Project, Suite
from .errors import SetupError

LIST_FORMAT = 1
LIST_TIMEOUT = 120.0


def _work(project: Project) -> Path:
    folder = project.root / ".devultest"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def fingerprint(project: Project) -> str:
    """What the listing depends on: every .gd under the suites path, by name and content, and the
    runner's and the kit's versions. Line endings are normalised, as sync's hashes are."""
    h = hashlib.sha256()
    kit = project.root / "addons" / sync.ADDON
    h.update(f"{__version__}|{sync.addon_version(kit) if kit.is_dir() else '-'}".encode())
    folder = project.root / project.suites_path
    for path in sorted(folder.rglob("*.gd")):
        h.update(b"\0" + path.relative_to(folder).as_posix().encode() + b"\0")
        h.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return h.hexdigest()


def list_suites(project: Project, machine: MachineFile, fresh: bool = False) -> dict[str, Suite]:
    folder = project.root / project.suites_path
    if not folder.is_dir():
        raise SetupError(f"no suites folder at {folder} - set [paths] suites")
    cache = _work(project) / "suites.json"
    key = fingerprint(project)
    if not fresh and cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = None
        if isinstance(data, dict) and data.get("fingerprint") == key:
            return _suites(project, data)
    data = _ask_godot(project, machine)
    data["fingerprint"] = key
    cache.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return _suites(project, data)


def _ask_godot(project: Project, machine: MachineFile) -> dict:
    if not machine.godot.is_file():
        raise SetupError(f"no Godot at {machine.godot} (from {machine.path})")
    launch.require_imported(project.root)
    work = _work(project)
    out, log = work / "suites.list.json", work / "suites.list.log"
    out.unlink(missing_ok=True)
    command = [str(machine.godot), "--headless", "--path", str(project.root), launch.ENTRY, "--",
               "--devul-list", "res://" + project.suites_path, "--devul-out", str(out)]
    done = launch.launch(command, LIST_TIMEOUT, log)
    if done.timed_out or done.exit_code != 0 or not out.is_file():
        tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-8:]
        raise SetupError(f"Godot could not list the suites (exit {done.exit_code}"
                         f"{', timed out' if done.timed_out else ''}) - see {log}"
                         + "".join(f"\n    {line}" for line in tail))
    try:
        data = json.loads(out.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise SetupError(f"the suite list {out} is not valid JSON: {e}") from e
    if data.get("format") != LIST_FORMAT:
        raise SetupError(f"suite list format {data.get('format')!r} is not one this runner reads "
                         "- run devultest sync")
    return data


def _suites(project: Project, data: dict) -> dict[str, Suite]:
    suites: dict[str, Suite] = {}
    for entry in data.get("suites", []):
        name = str(entry.get("name", ""))
        problem = entry.get("error")
        fixture = str(entry.get("fixture", ""))
        if problem is None and fixture and fixture not in project.fixtures:
            problem = f"its fixture '{fixture}' is not in [fixtures]"
        suites[name] = Suite(name, str(entry.get("path", "")),
                             tuple(str(t) for t in entry.get("tags", [])),
                             float(entry.get("timeout", 60)), fixture, problem)
    if not suites:
        raise SetupError(f"no suites under {project.root / project.suites_path} - "
                         "each is a folder with a suite.gd")
    return suites
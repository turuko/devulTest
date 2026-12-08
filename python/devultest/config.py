"""Reads the two config files: the project's devultest.toml and this machine's machine file.

Strict: an unknown section or key is an error, so a typo can never quietly switch a setting off.
"""
from __future__ import annotations

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import SetupError

PROJECT_FILE = "devultest.toml"
MACHINE_ENV = "DEVULTEST_MACHINE_FILE"
RESERVED_SECTIONS = {"fixtures", "capabilities", "agents", "world"}   # later parts' - accepted, ignored
PLATFORMS = {"windows", "linux", "macos"}
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_REQUIRED = object()
_KINDS = {str: "a string", bool: "true or false", int: "a whole number", float: "a number",
          list: "a list", dict: "a table"}


@dataclass(frozen=True)
class Machine:
    name: str
    platform: str
    rendered: bool


@dataclass(frozen=True)
class Suite:
    name: str
    args: tuple[str, ...]
    tags: tuple[str, ...]
    timeout: float
    engine_args: tuple[str, ...]


@dataclass(frozen=True)
class SuiteSet:
    name: str
    tags: tuple[str, ...]
    suites: tuple[str, ...]


@dataclass(frozen=True)
class Project:
    root: Path
    name: str
    godot: str
    results: Path
    baselines: Path
    machines: dict[str, Machine]
    suites: dict[str, Suite]
    sets: dict[str, SuiteSet]
    tolerances: dict[str, float]


@dataclass(frozen=True)
class MachineFile:
    path: Path
    name: str
    godot: Path
    jobs: int
    

class _Table:
    """One TOML table. Every key read is type-checked and ticked off; done() then rejects
    whatever was not read - which is how a misspelt key is caught."""

    def __init__(self, data: object, where: str):
        if not isinstance(data, dict):
            raise SetupError(f"{where} must be a table")
        self.data = data
        self.where = where
        self._read: set[str] = set()

    def get(self, key: str, kind: type, default: object = _REQUIRED):
        self._read.add(key)
        if key not in self.data:
            if default is _REQUIRED:
                raise SetupError(f"{self.where}: '{key}' is required")
            return default
        value = self.data[key]
        if kind is float and isinstance(value, int) and not isinstance(value, bool):
            value = float(value)
        if not isinstance(value, kind) or (kind in (int, float) and isinstance(value, bool)):
            raise SetupError(f"{self.where}: '{key}' must be {_KINDS[kind]}, not {value!r}")
        return value

    def strings(self, key: str, default: tuple[str, ...] | object = _REQUIRED) -> tuple[str, ...]:
        values = self.get(key, list, _REQUIRED if default is _REQUIRED else list(default))
        if not all(isinstance(v, str) for v in values):
            raise SetupError(f"{self.where}: '{key}' must be a list of strings")
        return tuple(values)

    def done(self, also_allowed: set[str] = frozenset()) -> None:
        unknown = sorted(set(self.data) - self._read - set(also_allowed))
        if unknown:
            raise SetupError(f"{self.where}: unknown {'key' if len(unknown) == 1 else 'keys'} "
                             + ", ".join(f"'{k}'" for k in unknown))
            
            
def find_project(explicit: Path | None = None) -> Path:
    if explicit is not None:
        root = explicit.resolve()
        if not (root / PROJECT_FILE).is_file():
            raise SetupError(f"no {PROJECT_FILE} in {root}")
        return root
    here = Path.cwd().resolve()
    for folder in (here, *here.parents):
        if (folder / PROJECT_FILE).is_file():
            return folder
    raise SetupError(f"no {PROJECT_FILE} in {here} or any folder above it - pass --project")


def _read_toml(path: Path) -> dict:
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except OSError as e:
        raise SetupError(f"cannot read {path}: {e.strerror}") from e
    except tomllib.TOMLDecodeError as e:
        raise SetupError(f"{path} is not valid TOML: {e}") from e


def _name(name: str, where: str) -> str:
    if not NAME.match(name):
        raise SetupError(f"{where}: '{name}' - names are lowercase letters, digits, '-' and '_'")
    return name


def load_project(root: Path) -> Project:
    top = _Table(_read_toml(root / PROJECT_FILE), PROJECT_FILE)

    project = _Table(top.get("project", dict), "[project]")
    name = project.get("name", str)
    godot = project.get("godot", str)
    project.done()

    paths = _Table(top.get("paths", dict, {}), "[paths]")
    results = root / paths.get("results", str, ".devultest/results")
    baselines = root / paths.get("baselines", str, "devultest/baselines")
    paths.done()

    machines: dict[str, Machine] = {}
    for mname, data in top.get("machines", dict).items():
        t = _Table(data, f"[machines.{_name(mname, '[machines]')}]")
        platform = t.get("platform", str)
        if platform not in PLATFORMS:
            raise SetupError(f"{t.where}: platform '{platform}' is not one of {sorted(PLATFORMS)}")
        machines[mname] = Machine(mname, platform, t.get("rendered", bool, False))
        t.done()
    if not machines:
        raise SetupError("[machines] lists no machine")

    suites: dict[str, Suite] = {}
    for sname, data in top.get("suites", dict).items():
        t = _Table(data, f"[suites.{_name(sname, '[suites]')}]")
        timeout = t.get("timeout", float, 300.0)
        if timeout <= 0:
            raise SetupError(f"{t.where}: 'timeout' must be above 0")
        suites[sname] = Suite(sname, t.strings("args"), t.strings("tags", ()), timeout,
                              t.strings("engine_args", ()))
        t.done()
    if not suites:
        raise SetupError("[suites] lists no suite")

    sets: dict[str, SuiteSet] = {}
    for set_name, data in top.get("sets", dict, {}).items():
        t = _Table(data, f"[sets.{set_name}]")
        tags, names = t.strings("tags", ()), t.strings("suites", ())
        t.done()
        if not tags and not names:
            raise SetupError(f"{t.where}: needs 'tags' or 'suites'")
        for n in names:
            if n != "*" and n not in suites:
                raise SetupError(f"{t.where}: names suite '{n}', which [suites] does not have")
        sets[set_name] = SuiteSet(set_name, tags, names)

    tolerances: dict[str, float] = {}
    for key, value in top.get("tolerances", dict, {}).items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise SetupError(f"[tolerances]: '{key}' must be a number, 0 or more")
        tolerances[key] = float(value)

    top.done(also_allowed=RESERVED_SECTIONS)
    return Project(root, name, godot, results, baselines, machines, suites, sets, tolerances)


def machine_file_path() -> Path:
    override = os.environ.get(MACHINE_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if not appdata:
            raise SetupError(f"APPDATA is not set - set {MACHINE_ENV} to the machine file's path")
        return Path(appdata) / "devultest" / "machine.toml"
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "devultest" / "machine.toml"


def load_machine(project: Project) -> MachineFile:
    path = machine_file_path()
    if not path.is_file():
        raise SetupError(f"no machine file at {path} - create it, or set {MACHINE_ENV}")
    t = _Table(_read_toml(path), str(path))
    name = t.get("name", str)
    godot = Path(t.get("godot", str))
    jobs = t.get("jobs", int, 1)
    t.done(also_allowed={"database"})
    if name not in project.machines:
        raise SetupError(f"{path}: machine '{name}' is not one of {PROJECT_FILE}'s machines "
                         f"({', '.join(sorted(project.machines))})")
    if jobs < 1:
        raise SetupError(f"{path}: 'jobs' must be 1 or more")
    return MachineFile(path, name, godot, jobs)
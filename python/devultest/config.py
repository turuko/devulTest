"""Reads the two config files: the project's devultest.toml and this machine's machine file.

Strict: an unknown section or key is an error, so a typo can never quietly switch a setting off.
"""
from __future__ import annotations
from collections.abc import Iterable

import os
import re
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .errors import SetupError

PROJECT_FILE = "devultest.toml"
MACHINE_ENV = "DEVULTEST_MACHINE_FILE"
RESERVED_SECTIONS = {"capabilities", "agents", "world"}   # later parts' - accepted, ignored
PLATFORMS = {"windows", "linux", "macos"}
NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")


@dataclass(frozen=True)
class Machine:
    name: str
    platform: str
    rendered: bool


@dataclass(frozen=True)
class Suite:
    """A suite as Godot listed it: where its suite.gd is and what it declares - or, when it
    cannot run, why."""
    name: str
    path: str                     # res:// path of its suite.gd
    tags: tuple[str, ...]
    timeout: float
    fixture: str                  # its key in [fixtures], or ""
    problem: str | None = None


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
    suites_path: str              # relative to the project, e.g. "Tools/Tests"
    machines: dict[str, Machine]
    fixtures: dict[str, str]      # key -> res:// scene
    adapter: str | None           # res:// script, or None
    sets: dict[str, SuiteSet]
    tolerances: dict[str, float]
    sets: dict[str, SuiteSet]
    tolerances: dict[str, float]
    engine_args: tuple[str, ...] = ()       # from [run]: added to every suite's Godot command
    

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
        self.data: dict[str, object] = data
        self.where = where
        self._read: set[str] = set()

    def _take(self, key: str, default: object) -> object:
        self._read.add(key)
        if key in self.data:
            return self.data[key]
        if default is None:
            raise SetupError(f"{self.where}: '{key}' is required")
        return default

    def _wrong(self, key: str, kind: str, value: object) -> SetupError:
        return SetupError(f"{self.where}: '{key}' must be {kind}, not {value!r}")

    def string(self, key: str, default: str | None = None) -> str:
        value = self._take(key, default)
        if not isinstance(value, str):
            raise self._wrong(key, "a string", value)
        return value

    def boolean(self, key: str, default: bool | None = None) -> bool:
        value = self._take(key, default)
        if not isinstance(value, bool):
            raise self._wrong(key, "true or false", value)
        return value

    def whole(self, key: str, default: int | None = None) -> int:
        value = self._take(key, default)
        if isinstance(value, bool) or not isinstance(value, int):
            raise self._wrong(key, "a whole number", value)
        return value

    def number(self, key: str, default: float | None = None) -> float:
        value = self._take(key, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise self._wrong(key, "a number", value)
        return float(value)

    def table(self, key: str, default: dict[str, object] | None = None) -> dict[str, object]:
        value = self._take(key, default)
        if not isinstance(value, dict):
            raise self._wrong(key, "a table", value)
        return value

    def strings(self, key: str, default: tuple[str, ...] | None = None) -> tuple[str, ...]:
        value = self._take(key, default)
        if isinstance(value, tuple):            # only ever the default
            return value
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            raise self._wrong(key, "a list of strings", value)
        return tuple(value)

    def done(self, also_allowed: Iterable[str] = ()) -> None:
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


def _res(path: str, where: str) -> str:
    if not path.startswith("res://"):
        raise SetupError(f"{where}: '{path}' must be a res:// path")
    return path


def load_project(root: Path) -> Project:
    top = _Table(_read_toml(root / PROJECT_FILE), PROJECT_FILE)

    project = _Table(top.table("project"), "[project]")
    name = project.string("name")
    godot = project.string("godot")
    adapter = project.string("adapter", "") or None
    project.done()
    if adapter is not None:
        _res(adapter, "[project] adapter")

    paths = _Table(top.table("paths", {}), "[paths]")
    results = root / paths.string("results", ".devultest/results")
    baselines = root / paths.string("baselines", "devultest/baselines")
    suites_path = paths.string("suites", "tests").strip("/")
    paths.done()

    machines: dict[str, Machine] = {}
    for mname, data in top.table("machines").items():
        t = _Table(data, f"[machines.{_name(mname, '[machines]')}]")
        platform = t.string("platform")
        if platform not in PLATFORMS:
            raise SetupError(f"{t.where}: platform '{platform}' is not one of {sorted(PLATFORMS)}")
        machines[mname] = Machine(mname, platform, t.boolean("rendered", False))
        t.done()
    if not machines:
        raise SetupError("[machines] lists no machine")

    if "suites" in top.data:
        raise SetupError("[suites] is gone - suites declare themselves in their suite.gd now "
                         "(devulTest 0.2): remove the table and set [paths] suites")

    fixtures: dict[str, str] = {}
    for key, value in top.table("fixtures", {}).items():
        _name(key, "[fixtures]")
        if not isinstance(value, str):
            raise SetupError(f"[fixtures]: '{key}' must be a res:// path")
        fixtures[key] = _res(value, f"[fixtures] {key}")

    sets: dict[str, SuiteSet] = {}
    for set_name, data in top.table("sets", {}).items():
        t = _Table(data, f"[sets.{set_name}]")
        tags, names = t.strings("tags", ()), t.strings("suites", ())
        t.done()
        if not tags and not names:
            raise SetupError(f"{t.where}: needs 'tags' or 'suites'")
        sets[set_name] = SuiteSet(set_name, tags, names)

    tolerances: dict[str, float] = {}
    for key, value in top.table("tolerances", {}).items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SetupError(f"[tolerances]: '{key}' must be a number")
        if value < 0:
            raise SetupError(f"[tolerances]: '{key}' must be 0 or more")
        tolerances[key] = float(value)

    run_table = _Table(top.table("run", {}), "[run]")
    engine_args = run_table.strings("engine_args", ())
    run_table.done()

    top.done(also_allowed=RESERVED_SECTIONS)
    return Project(root, name, godot, results, baselines, suites_path, machines, fixtures,
                   adapter, sets, tolerances, engine_args=engine_args)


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
    name = t.string("name")
    godot = Path(t.string("godot"))
    jobs = t.whole("jobs", 1)
    t.done(also_allowed={"database"})
    if name not in project.machines:
        raise SetupError(f"{path}: machine '{name}' is not one of {PROJECT_FILE}'s machines "
                         f"({', '.join(sorted(project.machines))})")
    if jobs < 1:
        raise SetupError(f"{path}: 'jobs' must be 1 or more")
    return MachineFile(path, name, godot, jobs)
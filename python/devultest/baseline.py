"""Baselines: what a suite's results looked like when the user last accepted them - one file per
suite per machine, committed in the project. Built from a results file; compared by diff.py."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from .config import Project
from .errors import SetupError
from .records import ResultsFile

FORMAT = 1


def identity(key: str, params: dict) -> str:
    """A measurement's identity: its key and its parameters, sorted - so the order the
    parameters were written in never matters."""
    return key + json.dumps(params or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def warning_signature(event: dict) -> str:
    """A warning, as the same warning across runs: the file it came from and its first line -
    not the line number, which moves whenever something above it changes."""
    lines = str(event.get("message", "")).splitlines()
    where = str(event.get("source", "")).split(" ", 1)[0].rsplit(":", 1)[0]
    return f"{where}: {lines[0] if lines else ''}"


def snapshot(results: ResultsFile) -> dict:
    checks: dict[str, dict] = {}
    places: dict[str, int] = {}
    for r in results.checks:
        group = r.get("group", "")
        place = places.get(group, 0)
        places[group] = place + 1
        checks[r.get("key", "")] = {"label": r.get("label", ""), "ok": bool(r.get("ok")),
                                    "group": group, "place": place}
    measures: dict[str, dict] = {}
    for r in results.of_kind("measure"):
        if r.get("volatile"):
            continue
        params = r.get("params") or {}
        measures[identity(r.get("key", ""), params)] = {
            "key": r.get("key", ""), "params": params, "value": r.get("value"),
            "unit": r.get("unit", ""), "label": r.get("label", "")}
    warnings = sorted({warning_signature(e) for e in results.events("warning")})
    return {"checks": checks, "measures": measures, "warnings": warnings}


def path_for(project: Project, machine: str, suite: str) -> Path:
    return project.baselines / machine / f"{suite}.json"


def load(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SetupError(f"cannot read the baseline {path}: {e}") from e
    if data.get("format") != FORMAT:
        raise SetupError(f"{path}: baseline format {data.get('format')!r} is not one this runner reads")
    return data


def render(snap: dict, *, suite: str, machine: str, run_id: str, git: dict, header: dict) -> str:
    """A baseline file's text - what `accept` writes, and what the coordinator commits for a
    baseline pull request (4c, decision 143): one rendering for both."""
    data = {
        "format": FORMAT, "suite": suite, "machine": machine,
        "accepted": {"run": run_id, "commit": git.get("commit"), "dirty": git.get("dirty"),
                     "at": datetime.now(timezone.utc).isoformat(timespec="seconds")},
        "kit": header.get("kit"), "godot": header.get("godot"),
        "godot_hash": header.get("godot_hash"),
        **snap,
    }
    return json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write(path: Path, snap: dict, *, suite: str, machine: str, run_id: str, git: dict,
          header: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render(snap, suite=suite, machine=machine, run_id=run_id, git=git, header=header),
                    encoding="utf-8")
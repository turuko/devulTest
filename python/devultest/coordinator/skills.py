"""Skills (66, 67): a procedure, the tools it may call, and the schema of its result. The generic
half ships in this package (agents/skills/<name>/: SKILL.md, result.schema.json; agents/guide.md).
A project adds its own notes beside each skill and a guide, in its repository - agents/ unless
devultest.toml's [agents] path says otherwise - read at its default branch's head, so a skill's
version is this package's version and that commit."""
from __future__ import annotations

import io
import json
import re
import sqlite3
import tomllib
import hashlib
from pathlib import Path

import jsonschema

from .. import __version__
from ..errors import Refused
from . import runs
from .settings import Settings
from collections.abc import Callable

FRONT = re.compile(r"^---\n(.*?)\n---\n", re.S)
NAME = re.compile(r"^[a-z][a-z0-9-]{0,63}$")

def _root() -> Path:
    return Path(__file__).resolve().parent.parent / "agents"


def names() -> list[str]:
    folder = _root() / "skills"
    return sorted(p.name for p in folder.iterdir() if (p / "SKILL.md").is_file()) if folder.is_dir() else []


def load(settings: Settings, project: str, name: str) -> dict:
    """A skill, whole: the generic procedure, the tools, the result schema, the project's notes and
    the project's guide, with the version they were read at."""
    if not NAME.match(name) or name not in names():
        raise Refused(f"no skill called '{name}' - there are: {', '.join(names()) or 'none'}")
    folder = _root() / "skills" / name
    meta, body = _front((folder / "SKILL.md").read_text(encoding="utf-8"))
    schema = json.loads((folder / "result.schema.json").read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator.check_schema(schema)
    commit, guide, notes = _project_half(settings, project, name)
    generic_guide = (_root() / "guide.md").read_text(encoding="utf-8") if (_root() / "guide.md").is_file() else ""
    digest = hashlib.sha256((folder / "SKILL.md").read_bytes()
                            + (folder / "result.schema.json").read_bytes()).hexdigest()[:7]
    return {"name": name, "description": meta.get("description", ""),
            "version": f"{__version__}+{digest}" + (f".{commit[:7]}" if commit else ""),
            "tools": meta.get("allowed-tools", "").split(), "procedure": body.strip(),
            "edits": meta.get("edits", "false").lower() == "true",     # may its agent edit the worktree (168)
            "project_notes": notes.strip(), "guide": "\n\n".join(t.strip() for t in (generic_guide, guide) if t.strip()),
            "result_schema": schema}


def render(skill: dict, item: int | None = None) -> str:
    """The skill as one text - for an MCP prompt, and (step 7) a launch prompt."""
    parts = [f"# Skill: {skill['name']} ({skill['version']})", skill["procedure"]]
    if skill["project_notes"]:
        parts += ["## In this project", skill["project_notes"]]
    if skill["guide"]:
        parts += ["## Background", skill["guide"]]
    parts += ["## Your result",
              f"Submit it with `submit_result(item, \"{skill['name']}\", result)` - a JSON object matching:",
              "```json\n" + json.dumps(skill["result_schema"], indent=2) + "\n```"]
    if item is not None:
        parts += ["## Your work item", f"Item #{item}. Claim it if you have not, then start with `get_work(item={item})`."]
    return "\n\n".join(parts)


def problems(db: sqlite3.Connection, project: str, skill: dict, result: object,
             commit_exists: Callable[[str], bool] | None = None) -> list[str]:
    """Why a result cannot be taken: where it breaks the skill's schema, then anything it points
    at that the coordinator does not hold. Empty when it can be taken."""
    validator = jsonschema.Draft202012Validator(skill["result_schema"])
    found = [f"{'/' + '/'.join(str(p) for p in e.absolute_path) if e.absolute_path else '(the result)'}: {e.message}"
             for e in sorted(validator.iter_errors(result), key=lambda e: list(map(str, e.absolute_path)))]
    if found or not isinstance(result, dict):
        return found[:20]

    def run_exists(run_id: str) -> bool:
        return db.execute("SELECT 1 FROM runs WHERE project = ? AND run = ?", (project, run_id)).fetchone() is not None

    def key_exists(key: str) -> bool:
        return db.execute("""SELECT 1 FROM checks c JOIN runs r ON r.id = c.run_id WHERE r.project = ? AND c.key = ?
                             UNION SELECT 1 FROM measures m JOIN runs r ON r.id = m.run_id
                             WHERE r.project = ? AND m.key = ? LIMIT 1""", (project, key, project, key)).fetchone() is not None

    for i, e in enumerate(result.get("evidence") or []):
        if e["kind"] in ("run", "diff", "log") and not run_exists(e["ref"]):
            found.append(f"/evidence/{i}/ref: no run '{e['ref']}' - {e['kind']} evidence names a run id")
        if e["kind"] in ("check", "measure") and not key_exists(e["ref"]):
            found.append(f"/evidence/{i}/ref: no {e['kind']} key '{e['ref']}'")
        if e["kind"] == "commit" and (commit_exists is None or not commit_exists(e["ref"])):
            found.append(f"/evidence/{i}/ref: no commit '{e['ref']}' in the project's repository")
    first = result.get("first_bad")
    if isinstance(first, dict):
        row = db.execute("SELECT commit_sha FROM runs WHERE project = ? AND run = ?", (project, first["run"])).fetchone()
        if row is None:
            found.append(f"/first_bad/run: no run '{first['run']}'")
        elif not (row["commit_sha"] or "").startswith(first["commit"]):
            found.append(f"/first_bad/commit: run '{first['run']}' is of commit {(row['commit_sha'] or '?')[:7]}, "
                         f"not {first['commit']}")
        if first.get("last_good_run") and not run_exists(first["last_good_run"]):
            found.append(f"/first_bad/last_good_run: no run '{first['last_good_run']}'")
    return found


def _front(text: str) -> tuple[dict[str, str], str]:
    text = text.replace("\r\n", "\n")
    match = FRONT.match(text)
    if not match:
        return {}, text
    meta = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            meta[key.strip()] = value.strip().strip('"')
    return meta, text[match.end():]


def _project_half(settings: Settings, project: str, name: str) -> tuple[str, str, str]:
    """(commit, guide, notes) from the project's default branch - empty when the coordinator does
    not run this project or the project has none."""
    p = settings.projects.get(project)
    if p is None:
        return "", "", ""
    log = io.StringIO()
    with runs.GIT_LOCK:
        root = runs.ensure_checkout(settings, p, log)
        runs.fetch_if_stale(p, root, log)
        commit = runs._git(p, ["rev-parse", "--verify", "--quiet", "origin/HEAD^{commit}"], root, log, check=False)
        if not commit:
            return "", "", ""
        show = lambda path: runs._git(p, ["show", f"{commit}:{path}"], root, log, check=False)
        try:
            agents = tomllib.loads(show("devultest.toml") or "").get("agents", {}).get("path", "agents")
        except tomllib.TOMLDecodeError:
            agents = "agents"
        agents = str(agents).strip("/")
        return commit, show(f"{agents}/guide.md"), show(f"{agents}/skills/{name}/project.md")
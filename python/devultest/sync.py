"""Copies the kit's Godot addon into a project's addons/devultest/, with a record of what it
wrote - so a later sync can tell an edit made in the project from a file it copied itself."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .errors import Refused, SetupError

ADDON = "devultest"
RECORD = ".devultest-sync"
_VERSION = re.compile(r'^\s*const\s+VERSION\s*:?=\s*"([^"]+)"', re.MULTILINE)


@dataclass(frozen=True)
class SyncResult:
    target: Path
    old_version: str | None
    new_version: str
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    
    
def addon_source() -> Path:
    here = Path(__file__).resolve().parent             # python/devultest
    packaged = here / "_addon"                         # inside a released package
    in_repo = here.parents[1] / "godot" / "addons" / ADDON   # an editable install
    for folder in (packaged, in_repo):
        if folder.is_dir():
            return folder
    raise SetupError(f"the kit's addon is not in this install - looked in {packaged} and {in_repo}")


def same_line(kit: str, runner: str) -> bool:
    """Whether a project's kit and a runner are one line - major and minor alike (115): patch
    releases change the runner, skills and coordinator, never what the kit and runner share."""
    return kit.split(".")[:2] == runner.split(".")[:2]


def addon_version(folder: Path) -> str:
    path = folder / "devul_version.gd"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as e:
        raise SetupError(f"cannot read {path}: {e.strerror}") from e
    match = _VERSION.search(text)
    if not match:
        raise SetupError(f"{path} has no VERSION constant")
    return match.group(1)


def _hash(path: Path) -> str:
    # Line endings normalised: git may check a text file out with CRLF on one machine and LF on
    # another, and that is not an edit.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _files(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): _hash(p)
            for p in sorted(folder.rglob("*")) if p.is_file() and p.name != RECORD}


def _record(target: Path) -> dict | None:
    path = target / RECORD
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def local_edits(target: Path) -> list[str]:
    """Files in the project's copy that differ from what the last sync wrote - changed, added or
    deleted there. With no record at all, every file in the folder is unknown."""
    current = _files(target)
    record = _record(target)
    if record is None:
        return sorted(current)
    written = record.get("files", {})
    return sorted(p for p in set(current) | set(written) if current.get(p) != written.get(p))


def sync(project_root: Path, force: bool = False) -> SyncResult:
    source = addon_source()
    target = project_root / "addons" / ADDON
    if target.exists() and target.resolve() == source.resolve():
        raise Refused(f"{target} is a link to the kit itself - there is nothing to copy")
    new_version = addon_version(source)
    wanted = _files(source)

    old_version, before = None, {}
    if target.exists():
        if not force:
            edits = local_edits(target)
            if edits:
                raise Refused("addons/devultest has changes made in the project, which a sync "
                              "would lose:\n  " + "\n  ".join(edits)
                              + "\nmove them into the kit, or sync with --force")
        record = _record(target)
        old_version = record.get("version") if record else None
        before = _files(target)
        shutil.rmtree(target)

    shutil.copytree(source, target, ignore=shutil.ignore_patterns(RECORD))
    (target / RECORD).write_text(
        json.dumps({"version": new_version, "files": wanted}, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")

    return SyncResult(
        target, old_version, new_version,
        added=tuple(sorted(set(wanted) - set(before))),
        changed=tuple(sorted(p for p in wanted if p in before and before[p] != wanted[p])),
        removed=tuple(sorted(set(before) - set(wanted))))
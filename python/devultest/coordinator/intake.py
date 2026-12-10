"""What /ingest does with a push: checks the token, unpacks the run's files - only the names a run
folder holds, nothing nested - keeps them untouched on disk, and indexes them."""
from __future__ import annotations

import hashlib
import io
import json
import re
import shutil
import tarfile
import uuid
from pathlib import Path

from . import store, work
from .settings import Settings

FILES = re.compile(r"^(run\.json|push\.json|diff\.json|[A-Za-z0-9_-]+\.(?:jsonl|log)|report\.(?:txt|md)|junit\.xml)$")
PLAIN = re.compile(r"^[A-Za-z0-9._-]+$")
MAX_UNPACKED = 256 * 1024 * 1024


class Denied(Exception):
    pass


class Conflict(Exception):
    pass


class Invalid(Exception):
    pass


def runs_root(settings: Settings) -> Path:
    return settings.database.parent / "runs"


def receive(settings: Settings, token: str, body: bytes) -> dict:
    with store.connect(settings.database) as db:
        pushed_by = store.check_token(db, token, "push") if token else None
    if pushed_by is None:
        raise Denied("no valid push token")
    return store_push(settings, body, pushed_by)


def store_push(settings: Settings, body: bytes, pushed_by: str) -> dict:
    """A push already allowed - from /ingest, or a run the coordinator made itself."""
    files = _unpack(body)
    if "run.json" not in files:
        raise Invalid("the push holds no run.json")
    try:
        manifest = json.loads(files["run.json"])
        origin = json.loads(files["push.json"]) if "push.json" in files else {}
        if "diff.json" in files:
            json.loads(files["diff.json"])
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise Invalid(f"unreadable JSON in the push: {e}") from e
    names = {k: str(manifest.get(k) or "") for k in ("project", "machine", "run")}
    for k, v in names.items():
        if not PLAIN.match(v):
            raise Invalid(f"run.json's {k} '{v}' is not a plain name")
    answer = {"project": names["project"], "machine": names["machine"], "run": names["run"]}
    content = _content_hash(files)

    with store.connect(settings.database) as db:
        existing = store.find_run(db, names["project"], names["machine"], names["run"])
        if existing is not None:
            if existing["content_hash"] == content:
                return {"status": "already in", **answer}
            raise Conflict(f"run {names['run']} of {names['project']} on {names['machine']} "
                           "is already in, with different content")
        final = runs_root(settings) / names["project"] / names["machine"] / names["run"]
        incoming = runs_root(settings) / ".incoming" / uuid.uuid4().hex
        incoming.mkdir(parents=True)
        try:
            for name, data in files.items():
                (incoming / name).write_bytes(data)
            final.parent.mkdir(parents=True, exist_ok=True)
            if final.exists():                 # left by an earlier push that failed to index
                shutil.rmtree(final)
            incoming.rename(final)
            
            run_id = store.add_run(db, final, manifest, origin, content, pushed_by)
            actions = work.on_run(db, run_id)
        except BaseException:
            shutil.rmtree(incoming, ignore_errors=True)
            shutil.rmtree(final, ignore_errors=True)
            raise
    return {"status": "stored", "suites": len(manifest.get("suites") or {}), "work": actions, **answer}


def _unpack(body: bytes) -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    total = 0
    try:
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            for member in tar:
                if not member.isfile() or not FILES.match(member.name):
                    raise Invalid(f"unexpected entry '{member.name}' - a push holds only a run "
                                  "folder's own files")
                total += member.size
                if total > MAX_UNPACKED:
                    raise Invalid("the push unpacks to more than 256 MB")
                data = tar.extractfile(member)
                if data is None:
                    raise Invalid(f"'{member.name}' cannot be read")
                files[member.name] = data.read()
    except (tarfile.TarError, EOFError, OSError) as e:
        raise Invalid(f"the push is not a gzipped tar: {e}") from e
    return files


def _content_hash(files: dict[str, bytes]) -> str:
    """The run's own files, not push.json - a retried push differs only in where it says it came from."""
    h = hashlib.sha256()
    for name in sorted(files):
        if name != "push.json":
            h.update(name.encode() + b"\0" + hashlib.sha256(files[name]).digest())
    return h.hexdigest()
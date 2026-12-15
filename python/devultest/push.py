"""devultest push: sends a run's folder to the coordinator - compressed, as it is - with where it
came from."""
from __future__ import annotations

import io
import json
import os
import re
import socket
import stat
import tarfile
import time
from pathlib import Path

from . import __version__, remote

FILES = re.compile(r"^(run\.json|diff\.json|[A-Za-z0-9_-]+\.(?:jsonl|log)|report\.(?:txt|md)|junit\.xml)$")
MAX_TOTAL = 256 * 1024 * 1024       # what the coordinator unpacks at most
OPEN_FLAGS = sum(getattr(os, f, 0) for f in ("O_NOFOLLOW", "O_NONBLOCK", "O_BINARY"))    # the ones this OS has

def origin() -> dict:
    """Where the run comes from: this machine, or a GitHub Actions run with its link and attempt."""
    meta: dict[str, object] = {"source": "local", "runner": __version__, "host": socket.gethostname()}
    if os.environ.get("GITHUB_ACTIONS") == "true":
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        repo, run_id = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_RUN_ID", "")
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "")
        meta.update(source="ci", ci_event=os.environ.get("GITHUB_EVENT_NAME"),
                    ci_ref=os.environ.get("GITHUB_REF"),
                    ci_url=f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else None,
                    ci_attempt=int(attempt) if attempt.isdigit() else None)
    return meta


def pack(folder: Path, meta: dict) -> bytes:
    """The run folder's own files, compressed: regular files only - a link is left out, never
    followed - and no more than the coordinator would unpack."""
    buffer = io.BytesIO()
    total = 0
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(folder.iterdir()):
            if not FILES.match(path.name):
                continue
            data = _plain_file(path, MAX_TOTAL - total)
            if data is None:
                continue
            total += len(data)
            info = tarfile.TarInfo(path.name)
            info.size, info.mtime, info.mode = len(data), int(time.time()), 0o644
            tar.addfile(info, io.BytesIO(data))
        data = json.dumps(meta, indent=2).encode()
        info = tarfile.TarInfo("push.json")
        info.size, info.mtime = len(data), int(time.time())
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def _plain_file(path: Path, limit: int) -> bytes | None:
    """A regular file's bytes, opened without following a link; None for anything else."""
    try:
        fd = os.open(path, os.O_RDONLY | OPEN_FLAGS)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        with os.fdopen(os.dup(fd), "rb") as f:
            data = f.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise ValueError(f"{path.name}: the run's files are over {MAX_TOTAL // (1024 * 1024)} MB")
    return data


def push(folder: Path, url: str | None) -> dict:
    return remote.call("/ingest", url=url, body=pack(folder, origin()),
                       content_type="application/gzip")
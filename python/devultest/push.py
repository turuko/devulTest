"""devultest push: sends a run's folder to the coordinator - compressed, as it is - with where it
came from."""
from __future__ import annotations

import io
import json
import os
import re
import socket
import tarfile
import time
from pathlib import Path

from . import __version__, remote

FILES = re.compile(r"^(run\.json|diff\.json|[A-Za-z0-9_-]+\.(?:jsonl|log)|report\.(?:txt|md)|junit\.xml)$")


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
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for path in sorted(folder.iterdir()):
            if path.is_file() and FILES.match(path.name):
                tar.add(path, arcname=path.name, recursive=False)
        data = json.dumps(meta, indent=2).encode()
        info = tarfile.TarInfo("push.json")
        info.size, info.mtime = len(data), int(time.time())
        tar.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def push(folder: Path, url: str | None) -> dict:
    return remote.call("/ingest", url=url, body=pack(folder, origin()),
                       content_type="application/gzip")
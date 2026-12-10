"""devultest push: sends a run's folder to the coordinator - compressed, as it is - with where it
came from. Standard library only, as the rest of the runner is."""
from __future__ import annotations

import io
import json
import os
import re
import socket
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import __version__
from .errors import Refused, SetupError

FILES = re.compile(r"^(run\.json|[A-Za-z0-9_-]+\.(?:jsonl|log)|report\.(?:txt|md)|junit\.xml)$")
URL_ENV = "DEVULTEST_COORDINATOR"
TOKEN_ENV = "DEVULTEST_COORDINATOR_TOKEN"


def origin() -> dict:
    """Where the run comes from: this machine, or a GitHub Actions run with its link."""
    meta = {"source": "local", "runner": __version__, "host": socket.gethostname()}
    if os.environ.get("GITHUB_ACTIONS") == "true":
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        repo, run_id = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_RUN_ID", "")
        meta.update(source="ci", ci_event=os.environ.get("GITHUB_EVENT_NAME"),
                    ci_ref=os.environ.get("GITHUB_REF"),
                    ci_url=f"{server}/{repo}/actions/runs/{run_id}" if repo and run_id else None)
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
    url = url or os.environ.get(URL_ENV)
    token = os.environ.get(TOKEN_ENV)
    if not url:
        raise SetupError(f"no coordinator - pass --to or set {URL_ENV}")
    if not token:
        raise SetupError(f"no token - set {TOKEN_ENV}")
    request = urllib.request.Request(
        url.rstrip("/") + "/ingest", data=pack(folder, origin()), method="POST",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/gzip",
                 "User-Agent": f"devultest/{__version__}"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("error", "")
        except (ValueError, UnicodeDecodeError):
            detail = ""
        if e.code == 409:
            raise Refused(detail) from e
        raise SetupError(f"the coordinator refused the push ({e.code})"
                         + (f": {detail}" if detail else "")) from e
    except urllib.error.URLError as e:
        raise SetupError(f"cannot reach the coordinator at {url}: {e.reason}") from e
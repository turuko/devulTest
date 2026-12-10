"""Talking to the coordinator from any machine: its URL and a token from the environment, JSON
back. Standard library only, as the rest of the runner is."""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request

from . import __version__
from .errors import Refused, SetupError

URL_ENV = "DEVULTEST_COORDINATOR"
TOKEN_ENV = "DEVULTEST_COORDINATOR_TOKEN"


def call(path: str, *, url: str | None = None, query: list[tuple[str, str]] | None = None,
         body: bytes | None = None, content_type: str | None = None, timeout: float = 120) -> dict:
    """GET one of the coordinator's routes - or POST, given a body - and return its JSON answer."""
    base = url or os.environ.get(URL_ENV)
    token = os.environ.get(TOKEN_ENV)
    if not base:
        raise SetupError(f"no coordinator - pass --to or set {URL_ENV}")
    if not token:
        raise SetupError(f"no token - set {TOKEN_ENV}")
    target = base.rstrip("/") + path + ("?" + urllib.parse.urlencode(query) if query else "")
    headers = {"Authorization": f"Bearer {token}", "User-Agent": f"devultest/{__version__}"}
    if content_type:
        headers["Content-Type"] = content_type
    request = urllib.request.Request(target, data=body, headers=headers,
                                     method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            detail = json.loads(e.read().decode("utf-8")).get("error", "")
        except (ValueError, UnicodeDecodeError):
            detail = ""
        if e.code == 409:
            raise Refused(detail) from e
        raise SetupError(f"the coordinator refused ({e.code})"
                         + (f": {detail}" if detail else "")) from e
    except urllib.error.URLError as e:
        raise SetupError(f"cannot reach the coordinator at {base}: {e.reason}") from e
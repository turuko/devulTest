"""The scrub (4c step 2c-3, decisions 156, 169): nothing the coordinator sends to GitHub may carry a
secret. Every write the App makes - an issue, a comment, a pull request, a commit's files - passes
`check` first, inside `github.App._call`, so no caller can go round it. It looks for the exact
secrets the coordinator holds (the App's private key, the webhook secret) and for anything shaped like
a credential: Anthropic keys, GitHub tokens, private-key blocks, devulTest's own tokens (`dvt_`). A hit
refuses the write: with the model keys out of every unit, a secret in outgoing text means isolation
failed somewhere, and the safest write is none. `alarm` then drains the fleet and opens an alert
issue that names what was found and where - never the value."""
from __future__ import annotations

import base64
import binascii
import re
from collections.abc import Iterator
from pathlib import Path

from . import store

PATTERNS: dict[str, re.Pattern[str]] = {
    "an Anthropic key": re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"),
    "a GitHub token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    "a private key": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    "a devulTest token": re.compile(r"\bdvt_[A-Za-z0-9_\-]{20,}"),
}
ALERT = ("devultest-alert", "b60205", "the coordinator stopped something it must never do")


def held(private_key: Path | None, webhook_secret: Path | None) -> dict[str, str]:
    """The exact secrets the coordinator holds, by what they are: the App's key whole and each long
    line of its body (a part of it is as bad as all of it), and the webhook secret."""
    found: dict[str, str] = {}
    for label, path in (("the App's private key", private_key), ("the webhook secret", webhook_secret)):
        try:
            text = path.read_text(encoding="utf-8").strip() if path is not None else ""
        except OSError:
            continue
        if len(text) >= 16:
            found[text] = label
        for line in text.splitlines():
            if len(line.strip()) >= 40 and not line.startswith("-----"):
                found[line.strip()] = label
    return found


def find(text: str, values: dict[str, str]) -> list[str]:
    """What a text carries: the labels of every exact secret and every pattern it matches."""
    hits = {label for value, label in values.items() if value in text}
    hits |= {label for label, pattern in PATTERNS.items() if pattern.search(text)}
    return sorted(hits)


def check(body: object, values: dict[str, str]) -> list[str]:
    """Every string in a request body, and the decoded content of a base64 file in it."""
    hits: set[str] = set()
    for text in _strings(body):
        hits.update(find(text, values))
    return sorted(hits)


def alarm(settings, app, method: str, path: str, found: list[str]) -> None:
    """A refused write: the fleet drained and an alert issue opened on the repository it was for -
    one alert while the fleet stays drained, however often the same text is tried again. Called by
    the App; the alert's own text names only what and where."""
    print(f"ALERT: a write to GitHub carried {', '.join(found)} ({method} {path}) - refused, fleet drained",
          flush=True)
    with store.connect(settings.database) as db:
        state = {r["key"]: r for r in db.execute(
            "SELECT key, value, updated FROM fleet_state WHERE key IN ('drained', 'scrub_alert')")}
        if "drained" in state and state["drained"]["value"] == "1" and "scrub_alert" in state \
                and state["scrub_alert"]["value"] == state["drained"]["updated"]:
            return                                  # this drain already has its alert
        now = store.now()
        for key, value in (("drained", "1"), ("scrub_alert", now)):
            db.execute("""INSERT INTO fleet_state (key, value, updated) VALUES (?, ?, ?)
                          ON CONFLICT (key) DO UPDATE SET value = excluded.value, updated = excluded.updated""",
                       (key, value, now))
    match = re.match(r"^/repos/([^/]+/[^/]+)/", path)
    if match is None:
        return
    repo = match.group(1)
    try:
        app.ensure_label(repo, *ALERT)
        app.open_issue(repo, "devulTest alert: a secret in text the coordinator was sending",
                       f"The coordinator refused a write to GitHub (`{method} {path.split('?')[0]}`): its text "
                       f"carried {', '.join(found)}. Nothing was sent.\n\nWith the model keys out of every agent's "
                       "unit, a secret in outgoing text means isolation failed somewhere. **The fleet is "
                       "drained:** no agents start. Find where the text came from in the coordinator's log, "
                       "rotate what leaked, then `devultest fleet resume` on the VPS.", [ALERT[0]])
    except Exception as e:                                  # the alert is best effort; the refusal stands
        print(f"ALERT: could not open the alert issue: {e}", flush=True)


def _strings(value: object) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        if value.get("encoding") == "base64" and isinstance(value.get("content"), str):
            try:
                yield base64.b64decode(value["content"]).decode("utf-8", errors="replace")
            except (binascii.Error, ValueError):
                pass
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
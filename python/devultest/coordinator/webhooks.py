"""GitHub's webhooks (4b step 3c, decisions 135, 136): a listener of its own on a local port, which
Tailscale Funnel - and only Funnel - exposes; MCP and ingest stay tailnet-only on theirs. Every
delivery's signature is checked against the App's webhook secret before anything is read. An issue
event is a doorbell - the coordinator re-reads that issue through the API; a finished workflow run
is recorded, which is what lets its items' triage start. A pull request on a branch of ours
rings for that PR (4c); every push is shown to the push watch (151)."""
from __future__ import annotations

import collections
import hashlib
import hmac
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import events, github, prs, store
from .settings import Settings

PATH = "/github/webhook"
MAX_BODY = 5 * 1024 * 1024        # GitHub's own cap is 25 MB; what we take is far smaller


def handle(settings: Settings, secret: bytes, event: str, delivery: str, signature: str, body: bytes,
           seen: collections.deque) -> tuple[int, str]:
    """One delivery: (status, what it did). Pure of HTTP, so the test can call it directly."""
    expected = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature or ""):
        return 401, "bad signature"
    if delivery in seen:
        return 200, "duplicate"
    seen.append(delivery)
    try:
        payload = json.loads(body)
    except ValueError:
        return 400, "not JSON"
    repo = ((payload.get("repository") or {}).get("full_name") or "")
    if event == "ping":
        return 200, "pong"
    if event in ("issues", "issue_comment"):
        issue = payload.get("issue") or {}
        labels = {label.get("name") for label in issue.get("labels", [])}
        if "work-item" in labels:
            events.BUS.post("github", (repo, issue.get("number")))
        if "lesson" in labels:
            events.BUS.post("lessons", (repo, issue.get("number")))
        return 202, f"{event} {payload.get('action')} {repo}#{issue.get('number')}"
    if event == "workflow_run" and payload.get("action") == "completed":
        run = payload.get("workflow_run") or {}
        if repo not in _repos(settings):
            return 202, f"workflow_run for {repo}: not a project of this coordinator"
        with store.connect(settings.database) as db:
            db.execute("""INSERT OR REPLACE INTO ci_completions (repo, run_id, attempt, conclusion, head_sha,
                          head_branch, workflow, completed) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                       (repo, int(run.get("id") or 0), int(run.get("run_attempt") or 1), run.get("conclusion"),
                        run.get("head_sha"), run.get("head_branch"), run.get("path") or run.get("name"),
                        store.now()))
        return 202, f"workflow_run {run.get('id')} completed: {run.get('conclusion')}"
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        if not ((pr.get("head") or {}).get("ref") or "").startswith(github.OURS):
            return 202, f"pull_request {payload.get('action')} {repo}#{pr.get('number')}: not ours"
        lesson = (pr.get("head") or {}).get("ref", "").startswith(github.OURS + "lesson-")
        events.BUS.post("lessons" if lesson else "pulls", (repo, pr.get("number")))
        return 202, f"pull_request {payload.get('action')} {repo}#{pr.get('number')}"
    if event == "push":
        if repo not in _repos(settings) | {settings.github.devultest_repository if settings.github else ""}:
            return 202, f"push to {repo}: not a repository of this coordinator"
        said = prs.watch_push(settings, repo, str(payload.get("ref") or ""),
                              str((payload.get("sender") or {}).get("login") or ""), str(payload.get("after") or ""))
        return 202, f"push {payload.get('ref')} by {(payload.get('sender') or {}).get('login')}: {said}"
    return 202, f"{event}: not used"


class Listener(threading.Thread):
    def __init__(self, settings: Settings):
        super().__init__(name="devultest-webhooks", daemon=True)
        self.settings = settings
        github_settings = settings.github
        if github_settings is None or github_settings.webhook_secret_file is None:
            raise ValueError("no [github] webhook_secret_file")
        self.secret = github_settings.webhook_secret_file.read_bytes().strip()
        self.port = github_settings.webhook_port
        self.seen: collections.deque = collections.deque(maxlen=1000)
        listener = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args) -> None:    # one line per delivery is printed below instead
                pass

            def _answer(self, status: int, text: str) -> None:
                data = json.dumps({"status": text}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._answer(404, "not found")

            def do_POST(self):
                if self.path.split("?")[0] != PATH:
                    return self._answer(404, "not found")
                length = int(self.headers.get("Content-Length") or 0)
                if length <= 0 or length > MAX_BODY:
                    return self._answer(413, "too large" if length else "empty")
                body = self.rfile.read(length)
                status, text = handle(listener.settings, listener.secret, self.headers.get("X-GitHub-Event", ""),
                                      self.headers.get("X-GitHub-Delivery", ""),
                                      self.headers.get("X-Hub-Signature-256", ""), body, listener.seen)
                print(f"webhook {self.headers.get('X-GitHub-Delivery', '?')}: {status} {text}", flush=True)
                self._answer(status, text)

        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)

    def run(self) -> None:
        self.server.serve_forever()


def _repos(settings: Settings) -> set[str]:
    out = set()
    for project in settings.projects.values():
        try:
            out.add(github.repo_of(project.repository))
        except github.GitHubError:
            pass
    return out
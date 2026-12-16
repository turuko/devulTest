"""The coordinator's GitHub identity: a GitHub App (111). It signs a short JWT with its private key,
trades it for an installation token limited to one repository and the permission asked for, and
keeps that token until shortly before it expires. Nothing else in the coordinator, and no agent,
ever holds a GitHub credential. Branches are written only through `create_branch` and
`advance_branch`, which refuse anything outside `devultest/` and never force (4c, decisions 144, 151);
nothing here can merge."""
from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
from collections.abc import Callable
import jwt

from .. import __version__
from . import scrub
from .settings import GitHubSettings

OURS = "devultest/"                    # the only branches the App may write (151)
WRITE = ("contents", "pull_requests")  # what a pull request's builder asks for, per repository
CHECKS = "checks"                      # check runs only - it cannot start or change a workflow (182)
REPO = re.compile(r"^(?:git@github\.com:|https://github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub answered {status}: {message}" if status else message)
        self.status = status


class Leak(GitHubError):
    """A write refused by the scrub: retrying it sends the same secret again - never retry."""


def defuse(text: str) -> str:
    """Text made inert on GitHub: no mentions, no issue or pull request references."""
    text = text.replace("@", "@\u200b")
    return re.sub(r"#(?=\d)", "#\u200b", text)


def repo_of(url: str) -> str:
    """owner/name, from a clone URL the config holds."""
    match = REPO.match(url)
    if not match:
        raise GitHubError(0, f"'{url}' is not a GitHub repository URL")
    return match.group(1)


class App:
    def __init__(self, settings: GitHubSettings, on_leak: Callable[[App, str, str, list[str]], None] | None = None):
        self.settings = settings
        self._tokens: dict[tuple[str, tuple[str, ...]], tuple[str, float]] = {}
        self._lock = threading.Lock()
        self._bot: str | None = None
        self._held: dict[str, str] | None = None
        self._on_leak = on_leak           # what a refused write sets off: the fleet drained, an alert (156)
        self._alarming = False

    # --- the calls the coordinator makes -------------------------------------------------------

    def ensure_label(self, repo: str, name: str, color: str, description: str) -> None:
        status, body = self._call("POST", f"/repos/{repo}/labels", self._token(repo, "issues"),
                                  {"name": name, "color": color, "description": description}, ok=(201, 422))
        if status == 422 and not any(e.get("code") == "already_exists" for e in body.get("errors", [])):
            raise GitHubError(status, body.get("message", "label refused"))

    def open_issue(self, repo: str, title: str, body: str, labels: list[str]) -> dict:
        _, answer = self._call("POST", f"/repos/{repo}/issues", self._token(repo, "issues"),
                               {"title": title, "body": body, "labels": labels}, ok=(201,))
        return {"number": answer["number"], "url": answer["html_url"],
                "labels": [label["name"] for label in answer.get("labels", [])]}

    def issue(self, repo: str, number: int) -> dict:
        _, answer = self._call("GET", f"/repos/{repo}/issues/{number}", self._token(repo, "issues"), ok=(200,))
        return answer

    def issues_since(self, repo: str, label: str, since: str) -> list[dict]:
        """Issues with the label updated at or after `since` - open and closed."""
        query = urllib.parse.urlencode({"labels": label, "state": "all", "since": since, "per_page": 100})
        _, answer = self._call("GET", f"/repos/{repo}/issues?{query}", self._token(repo, "issues"), ok=(200,))
        return answer.get("items", [])

    def update_issue(self, repo: str, number: int, **fields) -> dict:
        _, answer = self._call("PATCH", f"/repos/{repo}/issues/{number}", self._token(repo, "issues"), fields,
                               ok=(200,))
        return answer

    def comments(self, repo: str, number: int) -> list[dict]:
        _, answer = self._call("GET", f"/repos/{repo}/issues/{number}/comments?per_page=100",
                               self._token(repo, "issues"), ok=(200,))
        return answer.get("items", [])

    def comment(self, repo: str, number: int, text: str) -> None:
        self._call("POST", f"/repos/{repo}/issues/{number}/comments", self._token(repo, "issues"),
                   {"body": text}, ok=(201,))

    def issue_state(self, repo: str, number: int) -> tuple[str, str | None]:
        """('open' | 'closed', None | 'completed' | 'not_planned' | 'reopened' | 'duplicate')."""
        _, answer = self._call("GET", f"/repos/{repo}/issues/{number}", self._token(repo, "issues"), ok=(200,))
        return answer["state"], answer.get("state_reason")

    # --- pull requests and the commits under them (4c) -----------------------------------------

    def default_branch(self, repo: str) -> str:
        _, answer = self._call("GET", f"/repos/{repo}", self._token(repo, WRITE), ok=(200,))
        return answer["default_branch"]

    def branch_head(self, repo: str, branch: str) -> str | None:
        status, answer = self._call("GET", f"/repos/{repo}/git/ref/heads/{_quote(branch)}", self._token(repo, WRITE),
                                    ok=(200, 404))
        return None if status == 404 else answer["object"]["sha"]

    def tree_of(self, repo: str, commit: str) -> str:
        _, answer = self._call("GET", f"/repos/{repo}/git/commits/{commit}", self._token(repo, WRITE), ok=(200,))
        return answer["tree"]["sha"]

    def file(self, repo: str, path: str, ref: str) -> tuple[str, str] | None:
        """(blob sha, text) of a file at a ref - None when it is not there."""
        status, answer = self._call("GET", f"/repos/{repo}/contents/{_quote(path)}?ref={_quote(ref)}",
                                    self._token(repo, WRITE), ok=(200, 404))
        if status == 404 or answer.get("type") != "file":
            return None
        text = base64.b64decode(answer.get("content") or "").decode("utf-8", errors="replace")
        return answer["sha"], text

    def tree_with(self, repo: str, base_tree: str, files: dict[str, str]) -> str:
        """A tree: `base_tree` with these files' text in place."""
        _, answer = self._call("POST", f"/repos/{repo}/git/trees", self._token(repo, WRITE),
                               {"base_tree": base_tree, "tree": [{"path": path, "mode": "100644", "type": "blob",
                                                                  "content": text} for path, text in files.items()]},
                               ok=(201,))
        return answer["sha"]

    def blob(self, repo: str, data: bytes) -> str:
        """A blob of any bytes - for a file that is not UTF-8 text."""
        _, answer = self._call("POST", f"/repos/{repo}/git/blobs", self._token(repo, WRITE),
                               {"content": base64.b64encode(data).decode(), "encoding": "base64"}, ok=(201,))
        return answer["sha"]

    def tree_from(self, repo: str, base_tree: str, entries: list[dict]) -> str:
        """A tree: `base_tree` with these entries - {path, mode, and content (text), sha (a blob) or
        sha None (deleted)} - in place."""
        _, answer = self._call("POST", f"/repos/{repo}/git/trees", self._token(repo, WRITE),
                               {"base_tree": base_tree, "tree": [{"type": "blob", **e} for e in entries]}, ok=(201,))
        return answer["sha"]

    def check_run(self, repo: str, head_sha: str, name: str, conclusion: str, title: str, summary: str) -> int:
        """A finished check run on a commit - how the gate shows on a pull request (182, 187)."""
        _, answer = self._call("POST", f"/repos/{repo}/check-runs", self._token(repo, CHECKS),
                               {"name": name, "head_sha": head_sha, "status": "completed", "conclusion": conclusion,
                                "output": {"title": title[:250], "summary": summary[:60000]}}, ok=(201,))
        return answer["id"]

    def commit_on(self, repo: str, message: str, tree: str, parent: str) -> str:
        """A commit by the App - no author given, so GitHub signs it as the App's."""
        _, answer = self._call("POST", f"/repos/{repo}/git/commits", self._token(repo, WRITE),
                               {"message": message, "tree": tree, "parents": [parent]}, ok=(201,))
        return answer["sha"]

    def create_branch(self, repo: str, branch: str, commit: str) -> bool:
        """A new branch of ours; False if the name is taken."""
        _ours(branch)
        status, _ = self._call("POST", f"/repos/{repo}/git/refs", self._token(repo, WRITE),
                               {"ref": f"refs/heads/{branch}", "sha": commit}, ok=(201, 422))
        return status == 201

    def advance_branch(self, repo: str, branch: str, commit: str) -> None:
        """A branch of ours moved forward - never forced: GitHub refuses anything but a fast-forward.
        The caller has checked that the coordinator made this branch and no person has pushed to it."""
        _ours(branch)
        self._call("PATCH", f"/repos/{repo}/git/refs/heads/{_quote(branch)}", self._token(repo, WRITE),
                   {"sha": commit, "force": False}, ok=(200,))

    def open_pull(self, repo: str, title: str, head: str, base: str, body: str) -> dict:
        """A draft pull request from a branch of ours."""
        _ours(head)
        _, answer = self._call("POST", f"/repos/{repo}/pulls", self._token(repo, WRITE),
                               {"title": title, "head": head, "base": base, "body": body, "draft": True},
                               ok=(201,))
        return {"number": answer["number"], "url": answer["html_url"], "head": answer["head"]["sha"]}

    def pull(self, repo: str, number: int) -> dict:
        _, answer = self._call("GET", f"/repos/{repo}/pulls/{number}", self._token(repo, WRITE), ok=(200,))
        return answer

    def close_pull(self, repo: str, number: int) -> None:
        self._call("PATCH", f"/repos/{repo}/pulls/{number}", self._token(repo, WRITE), {"state": "closed"}, ok=(200,))

    def bot_login(self) -> str:
        """The App's own user on GitHub (`<slug>[bot]`) - how its pushes are recognised (151)."""
        if self._bot is None:
            _, answer = self._call("GET", "/app", self._jwt(), ok=(200,), bearer=True)
            self._bot = f"{answer['slug']}[bot]"
        return self._bot

    # --- tokens --------------------------------------------------------------------------------

    def _jwt(self) -> str:
        now = int(time.time())
        key = self.settings.private_key.read_text(encoding="utf-8")
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(self.settings.app_id)}, key,
                          algorithm="RS256")

    def _token(self, repo: str, permission: str | tuple[str, ...]) -> str:
        """An installation token for one repository and the permissions named - asked for, not assumed."""
        wanted = (permission,) if isinstance(permission, str) else tuple(sorted(permission))
        with self._lock:
            held = self._tokens.get((repo, wanted))
            if held and held[1] - time.time() > 300:
                return held[0]
            app = self._jwt()
            _, installation = self._call("GET", f"/repos/{repo}/installation", app, ok=(200,), bearer=True)
            _, answer = self._call("POST", f"/app/installations/{installation['id']}/access_tokens", app,
                                   {"repositories": [repo.split("/", 1)[1]],
                                    "permissions": {name: "write" for name in wanted}},
                                   ok=(201,), bearer=True)
            expires = time.time() + 3300                 # GitHub's are an hour; renewed well before
            self._tokens[(repo, wanted)] = (answer["token"], expires)
            return answer["token"]

    def _call(self, method: str, path: str, token: str, body: dict | None = None, ok=(200,),
              bearer: bool = False) -> tuple[int, dict]:
        if body is not None and not bearer:                 # every write the App makes: the scrub (156, 169)
            if self._held is None:
                self._held = scrub.held(self.settings.private_key, self.settings.webhook_secret_file)
            found = scrub.check(body, self._held)
            if found:
                if self._on_leak is not None and not self._alarming:
                    self._alarming = True
                    try:
                        self._on_leak(self, method, path, found)
                    finally:
                        self._alarming = False
                raise Leak(0, f"refused: the text held {', '.join(found)} - nothing was sent")
        request = urllib.request.Request(
            self.settings.api_url.rstrip("/") + path, method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                     "Authorization": f"{'Bearer' if bearer else 'token'} {token}",
                     "User-Agent": f"devultest-coordinator/{__version__}",
                     **({"Content-Type": "application/json"} if body is not None else {})})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                status, text = response.status, response.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode("utf-8", errors="replace")
        except (urllib.error.URLError, OSError) as e:
            raise GitHubError(0, f"cannot reach GitHub: {getattr(e, 'reason', e)}") from e
        try:
            answer = json.loads(text) if text else {}
        except ValueError:
            answer = {"message": text[:200]}
        if status not in ok:
            raise GitHubError(status, answer.get("message", "") if isinstance(answer, dict) else str(answer))
        return status, answer if isinstance(answer, dict) else {"items": answer}


def _ours(branch: str) -> None:
    """The one check every branch write passes: a branch under `devultest/`, nothing else (151)."""
    if not branch.startswith(OURS) or len(branch) <= len(OURS) or ".." in branch or branch.endswith("/") \
            or any(c in branch for c in " ~^:?*[\\") or branch.startswith("-"):
        raise GitHubError(0, f"refused: the coordinator writes only branches under {OURS}, not '{branch}'")


def _quote(text: str) -> str:
    return urllib.parse.quote(text, safe="/")
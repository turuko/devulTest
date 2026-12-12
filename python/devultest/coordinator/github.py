"""The coordinator's GitHub identity: a GitHub App (111). It signs a short JWT with its private key,
trades it for an installation token limited to one repository and the permission asked for, and
keeps that token until shortly before it expires. Nothing else in the coordinator, and no agent,
ever holds a GitHub credential."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import jwt

from .. import __version__
from .settings import GitHubSettings

REPO = re.compile(r"^(?:git@github\.com:|https://github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$")


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub answered {status}: {message}" if status else message)
        self.status = status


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
    def __init__(self, settings: GitHubSettings):
        self.settings = settings
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}
        self._lock = threading.Lock()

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

    # --- tokens --------------------------------------------------------------------------------

    def _jwt(self) -> str:
        now = int(time.time())
        key = self.settings.private_key.read_text(encoding="utf-8")
        return jwt.encode({"iat": now - 60, "exp": now + 540, "iss": str(self.settings.app_id)}, key,
                          algorithm="RS256")

    def _token(self, repo: str, permission: str) -> str:
        """An installation token for one repository and one permission - asked for, not assumed."""
        with self._lock:
            held = self._tokens.get((repo, permission))
            if held and held[1] - time.time() > 300:
                return held[0]
            app = self._jwt()
            _, installation = self._call("GET", f"/repos/{repo}/installation", app, ok=(200,), bearer=True)
            _, answer = self._call("POST", f"/app/installations/{installation['id']}/access_tokens", app,
                                   {"repositories": [repo.split("/", 1)[1]], "permissions": {permission: "write"}},
                                   ok=(201,), bearer=True)
            expires = time.time() + 3300                 # GitHub's are an hour; renewed well before
            self._tokens[(repo, permission)] = (answer["token"], expires)
            return answer["token"]

    def _call(self, method: str, path: str, token: str, body: dict | None = None, ok=(200,),
              bearer: bool = False) -> tuple[int, dict]:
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
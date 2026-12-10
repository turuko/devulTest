"""The coordinator's own config file: where it listens, the names it answers to, where its
database is, and the projects it may run. Strict, as devultest.toml is - an unknown key is an
error."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..config import _read_toml, _Table
from ..errors import SetupError

import re


DEFAULT_PATH = Path("/etc/devultest/coordinator.toml")
HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*$")


@dataclass(frozen=True)
class ProjectSettings:
    name: str
    repository: str               # what start_run fetches, e.g. git@github.com:owner/repo.git
    deploy_key: Path              # a read-only deploy key for it, readable only by the service


@dataclass(frozen=True)
class GitHubSettings:
    app_id: int
    private_key: Path             # the app's private key, readable only by the service
    devultest_repository: str     # owner/name - where lessons for devulTest's generic half go
    api_url: str = "https://api.github.com"


@dataclass(frozen=True)
class Settings:
    path: Path
    host: str
    port: int
    names: tuple[str, ...]        # the names clients use to reach it, e.g. vps.tailnet.ts.net
    database: Path
    projects: dict[str, ProjectSettings] = field(default_factory=dict)
    github: GitHubSettings | None = None
    
    @property
    def url(self) -> str:
        """Where clients reach it: the first name, through tailscale serve; else where it listens."""
        return f"https://{self.names[0]}" if self.names else f"http://{self.host}:{self.port}"


def load(path: Path = DEFAULT_PATH) -> Settings:
    top = _Table(_read_toml(path), str(path))

    server = _Table(top.table("server"), "[server]")
    host = server.string("host", "127.0.0.1")
    port = server.whole("port", 8765)
    names = server.strings("names", ())
    for name in names:
        if not HOST.match(name):
            raise SetupError(f"{path}: [server] names: '{name}' is not a host name")
    server.done()
    if not 0 < port < 65536:
        raise SetupError(f"{path}: [server] port {port} is not a port")

    store = _Table(top.table("database"), "[database]")
    database = Path(store.string("path"))
    store.done()

    projects = {}
    for name, table in top.table("projects", {}).items():
        t = _Table(table, f"[projects.{name}]")
        projects[name] = ProjectSettings(name, t.string("repository"), Path(t.string("deploy_key")))
        t.done()

    github = None
    if "github" in top.data:
        g = _Table(top.table("github"), "[github]")
        github = GitHubSettings(g.whole("app_id"), Path(g.string("private_key")),
                                g.string("devultest_repository"), g.string("api_url", "https://api.github.com"))
        g.done()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github.devultest_repository):
            raise SetupError(f"{path}: [github] devultest_repository '{github.devultest_repository}' is not owner/name")

    top.done()
    return Settings(path, host, port, names, database, projects, github)
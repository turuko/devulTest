"""The coordinator's own config file: where it listens, the names it answers to, where its
database is, and the projects it may run. Strict, as devultest.toml is - an unknown key is an
error."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..config import _read_toml, _Table
from ..errors import SetupError
from .harnesses import HARNESSES

import re


DEFAULT_PATH = Path("/etc/devultest/coordinator.toml")
PROFILES_D = "profiles.d"           # beside the config: a file per added agent (208, 220)
CODEX = "/opt/devultest/harnesses/codex/current/package/vendor/x86_64-unknown-linux-musl/bin/codex"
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
    judges: tuple[str, ...] = ()  # GitHub logins whose /verdict and /check comments count (131)
    webhook_secret_file: Path | None = None   # the App's webhook secret: with it, the listener starts (135)
    webhook_port: int = 8766      # the listener's local port - the one Tailscale Funnel exposes

@dataclass(frozen=True)
class Profile:
    """What runs and how it pays - not a job: any profile takes any work, in the order the config
    lists them (127)."""
    name: str
    harness: str                  # an adapter in harnesses.py - "claude-code" or "codex"
    model: str                    # name a model the same way in every profile: a check pass needs a different one
    auth: str                     # "api-key" (the Console's credits) or "subscription" (the fallback)
    concurrent: int
    time_minutes: int
    budget_usd: float | None      # per run, for api-key profiles
    max_turns: int
    fallback_for: str | None      # the profile this one stands in for when its credits run out
    enabled: bool


@dataclass(frozen=True)
class SkillLimits:
    """A skill's own limits, in place of its profile's (186): a fix reads more, edits and runs tests."""
    budget_usd: float | None = None   # per lease, for api-key profiles
    time_minutes: int | None = None
    max_turns: int | None = None
    test_runs: int | None = None      # test_patch runs a lease


@dataclass(frozen=True)
class Price:
    """A model's price in USD per million tokens (211): what the proxy's counts cost. `cached` is a
    read from the provider's prompt cache, `cache_write` a write to it (Anthropic's; input if unset)."""
    input: float
    output: float
    cached: float
    cache_write: float


@dataclass(frozen=True)
class FleetSettings:
    coordinator_url: str          # how an agent on this machine reaches the coordinator
    claude: Path = Path("/usr/local/bin/claude")
    proxy: str = "http://127.0.0.1:8888"   # tinyproxy: the subscription's way out while its token is in the unit
    api_key_file: Path | None = None      # no longer read here: the model proxy holds the key (155)
    oauth_token_file: Path | None = None
    daily_usd: float = 5.0
    settle_minutes: int = 5
    model_proxy: str = "http://127.0.0.1:8890"   # the key-injecting proxy, which agents are pointed at (155)
    subscription_via_proxy: bool = False         # a subscription token injected too - once proven live
    require_sandbox_check: bool = True           # no agent of a harness that has not passed on this unit (158)
    codex: Path = Path(CODEX)                    # the pinned Codex CLI, as `host agent add` installs it (220)
    
@dataclass(frozen=True)
class Settings:
    path: Path
    host: str
    port: int
    names: tuple[str, ...]        # the names clients use to reach it, e.g. vps.tailnet.ts.net
    database: Path
    projects: dict[str, ProjectSettings] = field(default_factory=dict)
    github: GitHubSettings | None = None
    fleet: FleetSettings | None = None
    profiles: dict[str, Profile] = field(default_factory=dict)
    skills: dict[str, SkillLimits] = field(default_factory=dict)
    prices: dict[str, Price] = field(default_factory=dict)      # by the model's canonical name (211)
        
    @property
    def url(self) -> str:
        """Where clients reach it: the first name, through tailscale serve; else where it listens."""
        return f"https://{self.names[0]}" if self.names else f"http://{self.host}:{self.port}"


def load(path: Path = DEFAULT_PATH) -> Settings:
    top = _Table(_read_toml(path), str(path))
    added = _profiles_d(path, top.data)
    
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
                                g.string("devultest_repository"), g.string("api_url", "https://api.github.com"),
                                tuple(j.lower() for j in g.strings("judges", ())),
                                Path(secret) if (secret := g.string("webhook_secret_file", "")) else None,
                                g.whole("webhook_port", 8766))
        g.done()
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", github.devultest_repository):
            raise SetupError(f"{path}: [github] devultest_repository '{github.devultest_repository}' is not owner/name")

    f = _Table(top.table("fleet", {}), "[fleet]")
    key, oauth = f.string("api_key_file", ""), f.string("oauth_token_file", "")
    fleet = FleetSettings(f"http://127.0.0.1:{port}", Path(f.string("claude", "/usr/local/bin/claude")),
                          f.string("proxy", "http://127.0.0.1:8888"), Path(key) if key else None,
                          Path(oauth) if oauth else None, f.number("daily_usd", 5.0), f.whole("settle_minutes", 5),
                          f.string("model_proxy", "http://127.0.0.1:8890"), f.boolean("subscription_via_proxy", False),
                          f.boolean("require_sandbox_check", True), Path(f.string("codex", CODEX)))
    f.done()

    profiles: dict[str, Profile] = {}
    for name, table in top.table("profiles", {}).items():
        t = _Table(table, f"[profiles.{name}]")
        auth = t.string("auth")
        budget = t.number("budget_usd", 0.0)
        profile = Profile(name, t.string("harness", "claude-code"), t.string("model"), auth,
                          t.whole("concurrent", 1), t.whole("time_minutes", 20),
                          budget or None, t.whole("max_turns", 60), t.string("fallback_for", "") or None,
                          t.boolean("enabled", True))
        t.done()
        where = f"{added.get(name, path)}: [profiles.{name}]"
        if profile.harness not in HARNESSES:
            raise SetupError(f"{where}: harness '{profile.harness}' - one of {', '.join(HARNESSES)}")
        if auth == "api-key" and profile.budget_usd is None:
            raise SetupError(f"{where}: an api-key profile needs budget_usd")
        if auth not in ("api-key", "subscription"):
            raise SetupError(f"{where}: auth is 'api-key' or 'subscription'")
        if auth not in HARNESSES[profile.harness].auths:
            raise SetupError(f"{where}: harness {profile.harness} takes auth {' or '.join(HARNESSES[profile.harness].auths)}")
        if auth == "subscription" and fleet.oauth_token_file is None and not fleet.subscription_via_proxy:
            raise SetupError(f"{where}: a subscription profile needs [fleet] oauth_token_file")
        profiles[name] = profile
    for profile in profiles.values():
        if profile.fallback_for and profile.fallback_for not in profiles:
            raise SetupError(f"{path}: [profiles.{profile.name}] falls back for '{profile.fallback_for}', "
                             "which is not a profile")

    limits: dict[str, SkillLimits] = {}
    for name, table in top.table("skills", {}).items():
        t = _Table(table, f"[skills.{name}]")
        budget, minutes = t.number("budget_usd", 0.0), t.whole("time_minutes", 0)
        turns, tests = t.whole("max_turns", 0), t.whole("test_runs", 0)
        t.done()
        if not (Path(__file__).resolve().parent.parent / "agents" / "skills" / name / "SKILL.md").is_file():
            raise SetupError(f"{path}: [skills.{name}] - there is no skill called '{name}'")
        if minutes > 50:              # the agent unit stops anything at an hour (RuntimeMaxSec=3600)
            raise SetupError(f"{path}: [skills.{name}] time_minutes {minutes} - at most 50: the agent unit "
                             "ends every lease at an hour, and the lease outlives its harness by ten minutes")
        if min(budget, minutes, turns, tests) < 0:
            raise SetupError(f"{path}: [skills.{name}] limits are positive")
        limits[name] = SkillLimits(budget or None, minutes or None, turns or None, tests or None)

    prices: dict[str, Price] = {}
    for name, table in top.table("prices", {}).items():
        t = _Table(table, f"[prices.{name}]")
        given = t.number("input")
        price = Price(given, t.number("output"), t.number("cached", given), t.number("cache_write", given))
        t.done()
        if min(price.input, price.output, price.cached, price.cache_write) < 0:
            raise SetupError(f"{path}: [prices.{name}] prices are positive")
        prices[name.strip().lower()] = price
    for profile in profiles.values():                  # a lease's budget is kept by the proxy from these (211)
        key = HARNESSES[profile.harness].canonical(profile.model) or profile.model.strip().lower()
        if profile.enabled and profile.auth == "api-key" and key not in prices:
            table = f'"{key}"' if "." in key else key          # a dot in a bare key would make a table of its own
            raise SetupError(f"{added.get(profile.name, path)}: [profiles.{profile.name}] pays per token for "
                             f"'{profile.model}' - give its price as [prices.{table}] (input, output, cached; "
                             "USD per million tokens)")

    top.done()
    return Settings(path, host, port, names, database, projects, github, fleet, profiles, limits, prices)


def _profiles_d(path: Path, data: dict) -> dict[str, Path]:
    """Each file in profiles.d beside the config, merged into it (220): one `[profiles.<name>]` and,
    if its model has none yet, its `[prices.<model>]` - nothing else, and no name given twice. The
    main config stays the developer's; an added agent is a file of its own. Returns where each
    added profile came from, for the errors."""
    folder = path.parent / PROFILES_D
    added: dict[str, Path] = {}
    for file in sorted(folder.glob("*.toml")) if folder.is_dir() else []:
        extra = _read_toml(file)
        if set(extra) - {"profiles", "prices"} or not isinstance(extra.get("profiles"), dict) \
                or len(extra["profiles"]) != 1 or not isinstance(extra.get("prices", {}), dict):
            raise SetupError(f"{file}: a profile file holds one [profiles.<name>] and, at most, its [prices.<model>]")
        name, table = next(iter(extra["profiles"].items()))
        if name in data.get("profiles", {}):
            raise SetupError(f"{file}: profile '{name}' is given twice")
        data.setdefault("profiles", {})[name] = table
        added[name] = file
        for model, price in extra.get("prices", {}).items():
            if model.strip().lower() in {m.strip().lower() for m in data.get("prices", {})}:
                raise SetupError(f"{file}: [prices.{model}] is given twice")
            data.setdefault("prices", {})[model] = price
    return added
"""devultest host (207): the machine the coordinator runs on, as this release expects it - its users
and groups, folders and modes, systemd units and polkit rules, the secrets' owners and modes, the
code and the config - checked, installed and upgraded by one command, run as root. The units and
rules ship in this package (system/), so each release carries the ones its code needs. What opens
the machine to a network (Tailscale), Godot and the harness CLIs are only checked: the developer
runs the command printed. A secret's value is never printed, logged or put on a command line."""
from __future__ import annotations

import base64
import difflib
import getpass
import grp
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import sqlite3
import stat
import subprocess
import tarfile
import time
import tomllib
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import __version__
from .errors import Refused, SetupError

SYSTEM = Path(__file__).resolve().parent / "system"
REPO = "https://github.com/turuko/devulTest.git"
TAG = re.compile(r"^v(\d+\.\d+\.\d+)$")
WAIT_MINUTES = 15                   # an upgrade waits this long for running leases and runs
HEALTH_SECONDS = 60
GUARDED = (".github", "addons/devultest", "devultest.toml")   # read-only in every worktree, with each project's baselines (152, 167)
SERVICES = ("devultest-coordinator.service", "devultest-model-proxy.service")
CHECKED = ("devultest-agent@.service", "devultest-run@.service")  # a change asks for the sandbox checks again (158)
GROUPS = ("devul", "devul-proxy", "devul-agent", "devul-run")
MEMBERS = {"devul-agent": "devul", "devul-run": "devul"}   # the coordinator shares leases and boxes through these
PROXY_KEYS = ("/etc/devultest/anthropic-api-key", "/etc/devultest/claude-oauth-token")   # as the proxy's unit names them
OPENAI_KEY = "/etc/devultest/openai-api-key"   # the proxy's unit names it too; asked for once a profile calls OpenAI
PROVIDER_KEYS = {"anthropic": PROXY_KEYS[0], "openai": OPENAI_KEY}
PINS = {"claude-code": ("2.1.345", "@anthropic-ai/claude-code"),   # each harness CLI this release is proven with (221)
        "codex": ("0.178.0", "@openai/codex")}
HARNESS_HOME = "/opt/devultest/harnesses"       # a pinned CLI per version, beside the others; `current` the one used
DOWNLOADS = {"codex": {                         # its static Linux build, as npm's own registry serves it - no Node needed
    "url": "https://registry.npmjs.org/@openai/codex/-/codex-0.178.0-linux-x64.tgz",
    "sha512": "sha512-B/+rnXGqC65TJO29PE38R2W/q+fdUe3l/+EMtStML5l2+0RHWO++8U2nOYMz26CYIeXO4b/m6eQluGbi9Upb+g==",
    "machines": ("x86_64", "amd64"),
    "binary": "package/vendor/x86_64-unknown-linux-musl/bin/codex"}}
UPSTREAMS = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com"}
MODELS = """import json, sys, urllib.request
provider, key_file, upstream = sys.argv[1:4]
key = open(key_file, encoding="utf-8").read().strip()
headers = {"x-api-key": key, "anthropic-version": "2023-06-01"} if provider == "anthropic" else {"Authorization": "Bearer " + key}
with urllib.request.urlopen(urllib.request.Request(upstream + "/v1/models?limit=1000", headers=headers), timeout=30) as answer:
    print(json.dumps(sorted(m["id"] for m in json.load(answer)["data"])))
"""                                 # run as devul-proxy, the one user that reads the keys: the ids only, never the key
NOLOGIN = "/usr/sbin/nologin"
LOADS = """import sys
from pathlib import Path
from devultest.errors import SetupError
from devultest.coordinator import settings
try:
    settings.load(Path(sys.argv[1]))
except SetupError as e:
    print(e)
    sys.exit(1)
except Exception as e:
    print(f"the check itself failed - {type(e).__name__}: {e}")
    sys.exit(2)
"""                                 # run by a version's own Python: does that version read this config?

@dataclass(frozen=True)
class Layout:
    """Where everything is. `root` is / on the machine, a folder in the test."""
    root: Path = Path("/")

    def at(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    @property
    def opt(self) -> Path: return self.at("/opt/devultest")
    @property
    def src(self) -> Path: return self.at("/opt/devultest/src")
    @property
    def venvs(self) -> Path: return self.at("/opt/devultest/venvs")
    @property
    def venv(self) -> Path: return self.at("/opt/devultest/venv")          # a link to venvs/<version>
    @property
    def etc(self) -> Path: return self.at("/etc/devultest")
    @property
    def config(self) -> Path: return self.at("/etc/devultest/coordinator.toml")
    @property
    def state(self) -> Path: return self.at("/var/lib/devultest")
    @property
    def backups(self) -> Path: return self.at("/var/lib/devultest/backups")
    @property
    def units(self) -> Path: return self.at("/etc/systemd/system")
    @property
    def polkit(self) -> Path: return self.at("/etc/polkit-1/rules.d")

    def real(self, path: Path) -> str:
        """A path as the machine knows it - for units and the commands printed."""
        return "/" + str(path.relative_to(self.root)).lstrip("/") if self.root != Path("/") else str(path)


class System:
    """What host asks of the machine, in one place - so the test can stand in for it."""

    def is_root(self) -> bool:
        return os.geteuid() == 0

    def user(self, name: str) -> tuple[str, str] | None:
        """(home, primary group) - or None."""
        try:
            u = pwd.getpwnam(name)
        except KeyError:
            return None
        return u.pw_dir, grp.getgrgid(u.pw_gid).gr_name

    def group(self, name: str) -> list[str] | None:
        try:
            return list(grp.getgrnam(name).gr_mem)
        except KeyError:
            return None

    def owner(self, path: Path) -> tuple[str, str]:
        s = path.lstat()
        try:
            user = pwd.getpwuid(s.st_uid).pw_name
        except KeyError:
            user = str(s.st_uid)
        try:
            group = grp.getgrgid(s.st_gid).gr_name
        except KeyError:
            group = str(s.st_gid)
        return user, group

    def chown(self, path: Path, user: str, group: str) -> None:
        shutil.chown(path, user, group)

    def run(self, argv: list[str], cwd: Path | None = None, as_user: str | None = None,
            check: bool = True) -> subprocess.CompletedProcess:
        full = (["runuser", "-u", as_user, "--"] if as_user else []) + argv
        done = subprocess.run(full, cwd=cwd, capture_output=True, text=True)
        if check and done.returncode != 0:
            raise Refused(f"{' '.join(argv[:4])} failed ({done.returncode}): {(done.stderr or done.stdout).strip()[-600:]}")
        return done

    def secret(self, prompt: str) -> str:
        return getpass.getpass(prompt + " (hidden): ").strip()

    def ask(self, prompt: str) -> str:
        return input(prompt + ": ").strip()

    def confirm(self, prompt: str) -> bool:
        return input(prompt + " [y/N] ").strip().lower() in ("y", "yes")

    def fetch(self, url: str, dest: Path) -> None:
        """A download, streamed to a file - checked by the caller before anything is made of it."""
        with urllib.request.urlopen(url, timeout=120) as answer, dest.open("wb") as out:
            shutil.copyfileobj(answer, out, 1 << 20)

    def health(self, url: str) -> dict | None:
        try:
            with urllib.request.urlopen(url, timeout=3) as answer:
                return json.loads(answer.read())
        except Exception:
            return None

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)

    def exec(self, argv: list[str]) -> int:
        os.execv(argv[0], argv)
        return 0                                    # never reached


@dataclass
class Item:
    """One way the machine differs from what this release expects."""
    area: str
    what: str
    now: str
    want: str
    fix: Callable[[], object] | None = None         # what install does about it - None: the developer does
    manual: str = ""                                # what the developer runs, when it is theirs
    unit: str = ""                                  # the unit or rule file it writes
    info: bool = False                              # said, not a difference


class Host:
    def __init__(self, layout: Layout = Layout(), system: System | None = None, config: Path | None = None):
        self.layout, self.system = layout, system or System()
        self.config = config or layout.config
        self._source: Path | None = None                # the config this version is judged by, if not self.config
        self._swapped = False                           # the staged config put in place by this switch
        self._settings, self._settings_error = None, None
        self.out: Callable[[str], None] = print

    # --- what is expected ----------------------------------------------------------------------

    @property
    def settings(self):
        if self._settings is None and self._settings_error is None:
            try:
                from .coordinator import settings
                self._settings = settings.load(self._source or self.config)
            except (SetupError, OSError, ImportError) as e:
                self._settings_error = str(e)
        return self._settings

    @property
    def staged(self) -> Path:
        """The config a release that needs config changes is given - put in place by the switch to it."""
        return self.config.with_name(self.config.name + ".next")

    @property
    def database(self) -> Path:
        return self.layout.at(str(self.settings.database)) if self.settings else self.layout.state / "coordinator.db"

    def check(self) -> list[Item]:
        items: list[Item] = []
        for part in (self._accounts, self._folders, self._config, self._secrets, self._code, self._units,
                     self._polkit, self._services, self._network, self._tools, self._checks):
            items += part()
        return items

    def _accounts(self) -> list[Item]:
        s, out = self.system, []
        for name in GROUPS:
            if s.group(name) is None:
                out.append(Item("accounts", f"group {name}", "missing", "a system group",
                                lambda name=name: s.run(["groupadd", "--system", name])))
        for name, home, primary in (("devul", self.layout.real(self.layout.state), "devul"),
                                    ("devul-proxy", "/nonexistent", "devul-proxy")):
            found = s.user(name)
            if found is None:
                out.append(Item("accounts", f"user {name}", "missing", f"a system user, group {primary}, no login",
                                lambda name=name, home=home, primary=primary: s.run(
                                    ["useradd", "--system", "--home-dir", home, "--no-create-home", "--shell", NOLOGIN,
                                     "--gid", primary, name])))
            elif name == "devul" and found[0] != home:
                out.append(Item("accounts", "user devul's home", found[0], home,
                                manual=f"usermod --home {home} devul   (its SSH key and machine file live there)"))
        for group, member in MEMBERS.items():
            members = s.group(group)
            if members is None or member not in members:
                out.append(Item("accounts", f"{member} in group {group}", "no", "yes",
                                lambda group=group, member=member: s.run(["usermod", "--append", "--groups", group, member])))
        return out

    def _folders(self) -> list[Item]:
        L = self.layout
        want = [(L.opt, "root", "root", 0o755), (L.venvs, "root", "root", 0o755), (L.etc, "root", "root", 0o755),
                (L.etc / "profiles.d", "root", "root", 0o755),
                (L.state, "devul", "devul", 0o750), (L.state / "leases", "devul", "devul-agent", 0o2770),
                (L.state / "runbox", "devul", "devul-run", 0o2770), (L.state / "godot-cache", "devul", "devul", 0o755),
                (L.state / ".ssh", "devul", "devul", 0o700), (L.backups, "root", "root", 0o700)]
        out = []
        for path, user, group, mode in want:
            out += self._node(path, user, group, mode, folder=True)
        database = self.database
        for path in (database, Path(f"{database}-wal"), Path(f"{database}-shm")):
            if path.exists():
                out += self._node(path, "devul", "devul", 0o640)
        return out

    def _node(self, path: Path, user: str, group: str, mode: int, folder: bool = False, area: str = "folders") -> list[Item]:
        s, shown = self.system, self.layout.real(path)
        if not path.exists():
            if not folder:
                return [Item(area, shown, "missing", f"{user}:{group} {mode:04o}")]
            return [Item(area, shown, "missing", f"{user}:{group} {mode:04o}",
                         lambda: (path.mkdir(parents=True), s.chown(path, user, group), os.chmod(path, mode)))]
        now_owner, now_mode = s.owner(path), stat.S_IMODE(path.lstat().st_mode)
        if now_owner != (user, group) or now_mode != mode:
            return [Item(area, shown, f"{':'.join(now_owner)} {now_mode:04o}", f"{user}:{group} {mode:04o}",
                         lambda: (s.chown(path, user, group), os.chmod(path, mode)))]
        return []

    def _config(self) -> list[Item]:
        if not self.config.exists():
            return [Item("config", self.layout.real(self.config), "missing", "the coordinator's config",
                         manual=f"write {self.layout.real(self.config)} - the Plan's set-up sections say what it holds")]
        out = self._node(self.config, "root", "root", 0o644, area="config")
        if self.settings is None:
            out.append(Item("config", self.layout.real(self.config), f"does not load: {self._settings_error}",
                            "loads with this version", manual="correct the config"))
        if self.staged.exists():
            out.append(Item("config", self.layout.real(self.staged), "waiting - the next upgrade puts it in place",
                            "", info=True))
        return out

    def _secrets(self) -> list[Item]:
        cfg, out = self.settings, []
        if cfg is None:
            return out
        wanted: list[tuple[Path, str, str, int, str]] = []          # path, owner, group, mode, kind
        if cfg.github is not None:
            wanted.append((self.layout.at(str(cfg.github.private_key)), "root", "devul", 0o640, "pem"))
            if cfg.github.webhook_secret_file is not None:
                wanted.append((self.layout.at(str(cfg.github.webhook_secret_file)), "root", "devul", 0o640, "line"))
        keys: list[str] = list(PROXY_KEYS)
        if any(_provider(p.harness) == "openai" for p in cfg.profiles.values()):
            keys.append(OPENAI_KEY)
        for key in keys:
            wanted.append((self.layout.at(key), "root", "devul-proxy", 0o640, "line"))
        for project in cfg.projects.values():
            wanted.append((self.layout.at(str(project.deploy_key)), "devul", "devul", 0o600, "deploy"))
        for path, user, group, mode, kind in wanted:
            shown = self.layout.real(path)
            if path.exists() and path.stat().st_size > 0:
                out += self._node(path, user, group, mode, area="secrets")
                continue
            if kind == "deploy":
                out.append(Item("secrets", shown, "missing", "a read-only deploy key", manual=(
                    f"runuser -u devul -- ssh-keygen -t ed25519 -N '' -f {shown}   then add {shown}.pub to the "
                    "project's GitHub repository as a read-only deploy key")))
            else:
                out.append(Item("secrets", shown, "missing or empty", f"{user}:{group} {mode:04o}",
                                lambda path=path, user=user, group=group, mode=mode, kind=kind:
                                self._write_secret(path, user, group, mode, kind)))
        return out

    def _write_secret(self, path: Path, user: str, group: str, mode: int, kind: str) -> None:
        shown = self.layout.real(path)
        if kind == "pem":
            source = Path(self.system.ask(f"the path of a copy of {path.name} on this machine (it is copied, not moved)"))
            data = source.read_bytes()
        else:
            data = (self.system.secret(f"the value for {shown}") + "\n").encode()
        if len(data.strip()) == 0:
            raise Refused(f"nothing given for {shown} - left as it was")
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.new")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, data)
        finally:
            os.close(fd)
        self.system.chown(tmp, user, group)
        os.chmod(tmp, mode)
        os.replace(tmp, path)

    def _code(self) -> list[Item]:
        L, s, out = self.layout, self.system, []
        if not (L.src / ".git").exists():
            out.append(Item("code", L.real(L.src), "missing", f"devulTest's source at v{__version__}",
                            lambda: (s.run(["git", "clone", "--quiet", REPO, str(L.src)]),
                                     s.run(["git", "-C", str(L.src), "-c", "advice.detachedHead=false", "checkout",
                                            "--quiet", f"v{__version__}"]))))
        built = L.venvs / __version__
        if L.venv.is_symlink():
            target = os.readlink(L.venv)
            if Path(target).name != __version__:
                out.append(Item("code", L.real(L.venv), f"-> {target}", f"-> venvs/{__version__}", manual=(
                    f"this is devultest {__version__}; upgrade with `devultest host upgrade v<version>`, or switch "
                    f"back with {L.real(L.venvs)}/{Path(target).name}/bin/devultest host switch --to {Path(target).name}")))
            elif not (built / "bin" / "devultest").exists():
                out.append(Item("code", L.real(built), "missing", f"devultest {__version__} installed",
                                lambda: self._build(__version__)))
            return out
        now = "a folder - the layout before host" if L.venv.is_dir() else "missing"
        out.append(Item("code", L.real(L.venv), now, f"a link to venvs/{__version__}, built from v{__version__}",
                        lambda: (self._build(__version__), self._link(__version__))))
        return out

    def _build(self, version: str) -> None:
        """A fresh venv for a version, from the source checked out at its tag."""
        L, s = self.layout, self.system
        tag = s.run(["git", "-C", str(L.src), "describe", "--tags", "--exact-match", "HEAD"], check=False).stdout.strip()
        if tag != f"v{version}":
            raise Refused(f"{L.real(L.src)} is at {tag or 'no tag'}, not v{version} - nothing built")
        target = L.venvs / version
        if target.exists():
            shutil.rmtree(target)
        L.venvs.mkdir(parents=True, exist_ok=True)
        s.run(["python3", "-m", "venv", str(target)])
        s.run([str(target / "bin" / "pip"), "install", "--quiet", f"{L.src}[coordinator]"])
        got = s.run([str(target / "bin" / "python"), "-I", "-c", "import devultest; print(devultest.__version__)"]).stdout.strip()
        if got != version:
            raise Refused(f"the venv built for {version} holds devultest {got}")

    def _link(self, version: str) -> None:
        """The venv link pointed at a version, in one step; a folder there (before host) kept aside."""
        L = self.layout
        if L.venv.exists() and not L.venv.is_symlink():
            L.venv.rename(L.opt / f"venv.before-host-{_stamp()}")
        tmp = L.opt / ".venv-link"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(f"venvs/{version}", tmp)
        os.replace(tmp, L.venv)
        self._restart = True

    def expected(self, name: str) -> str | None:
        """A unit or rule file's text as this release has it - None while it cannot be told."""
        folder = "units" if name.endswith(".service") else "polkit"
        text = (SYSTEM / folder / name).read_text(encoding="utf-8")
        if "@GUARDED@" in text:
            baselines = self._baselines()
            if baselines is None:
                return None
            lease = "/var/lib/devultest/leases/%i/worktree/"
            text = text.replace("@GUARDED@", " ".join(f"-{lease}{p}" for p in [*baselines, *GUARDED]))
        return text

    def _baselines(self) -> list[str] | None:
        """Each project's baselines folder, from its devultest.toml on the default branch the coordinator holds."""
        if self.settings is None:
            return None
        found = []
        for name in self.settings.projects:
            checkout = self.layout.state / "checkouts" / name
            text = self.system.run(["git", "-c", f"safe.directory={checkout}", "-C", str(checkout), "show",
                                    "origin/HEAD:devultest.toml"], check=False).stdout if checkout.exists() else ""
            try:
                folder = tomllib.loads(text).get("paths", {}).get("baselines")
            except tomllib.TOMLDecodeError:
                folder = None
            if not folder:
                return None
            found.append(str(folder).strip("/"))
        return found

    def _files(self, folder: Path, names: list[str], area: str) -> list[Item]:
        out = []
        for name in names:
            path, want = folder / name, self.expected(name)
            if want is None:
                out.append(Item(area, name, "cannot be told yet", "", manual=(
                    "the agent unit protects each project's baselines folder, read from the coordinator's own "
                    "checkout - start the coordinator once so it checks the project out, then run host install again")))
                continue
            now = path.read_text(encoding="utf-8") if path.is_file() else None
            if now != want:
                out.append(Item(area, self.layout.real(path), "missing" if now is None else _difference(now, want),
                                "as this release has it", lambda path=path, want=want: self._write_file(path, want),
                                unit=name))
            else:
                out += self._node(path, "root", "root", 0o644, area=area)
        return out

    def _write_file(self, path: Path, text: str) -> None:
        if path.is_file():
            keep = self._kept() / path.name
            if not keep.exists():
                shutil.copy2(path, keep)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.new")
        tmp.write_text(text, encoding="utf-8")
        self.system.chown(tmp, "root", "root")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
        self._changed.add(path.name)

    def _units(self) -> list[Item]:
        return self._files(self.layout.units, sorted(p.name for p in (SYSTEM / "units").iterdir()), "units")

    def _polkit(self) -> list[Item]:
        return self._files(self.layout.polkit, sorted(p.name for p in (SYSTEM / "polkit").iterdir()), "polkit")

    def _services(self) -> list[Item]:
        out, s = [], self.system
        for name in SERVICES:
            enabled = s.run(["systemctl", "is-enabled", name], check=False).stdout.strip()
            active = s.run(["systemctl", "is-active", name], check=False).stdout.strip()
            if enabled != "enabled" or active != "active":
                out.append(Item("services", name, f"{enabled or 'unknown'}, {active or 'unknown'}", "enabled, active",
                                lambda name=name: self._started.add(name)))
        return out

    def _network(self) -> list[Item]:
        """Tailscale: MCP and ingest on the tailnet only; the webhook listener alone through Funnel (82, 135)."""
        cfg, s = self.settings, self.system
        if cfg is None:
            return []
        status = s.run(["tailscale", "serve", "status"], check=False)
        if status.returncode != 0 and not status.stdout:
            return [Item("network", "tailscale", "not answering", "joined to the tailnet",
                         manual="install Tailscale and join the tailnet: https://tailscale.com/download/linux")]
        blocks = _serve_blocks(status.stdout)
        out = []
        main = [b for b in blocks if b["port"] == 443]
        if not any(f"127.0.0.1:{cfg.port}" in b["proxy"] for b in main):
            out.append(Item("network", "tailscale serve, port 443", "not the coordinator",
                            f"the tailnet only, to 127.0.0.1:{cfg.port}",
                            manual=f"tailscale serve --bg {cfg.port}"))
        if any(b["funnel"] for b in main):
            out.append(Item("network", "tailscale funnel, port 443", "on - MCP and ingest open to the internet",
                            "off", manual="tailscale funnel --https=443 off"))
        if cfg.github is not None and cfg.github.webhook_secret_file is not None:
            hook = [b for b in blocks if b["port"] == 8443]
            if not any(b["funnel"] and f"127.0.0.1:{cfg.github.webhook_port}" in b["proxy"] for b in hook):
                out.append(Item("network", "tailscale funnel, port 8443", "not the webhook listener",
                                f"Funnel on, to 127.0.0.1:{cfg.github.webhook_port}",
                                manual=f"tailscale funnel --bg --https=8443 http://127.0.0.1:{cfg.github.webhook_port}"))
        others = [b for b in blocks if b["funnel"] and b["port"] not in (443, 8443)]
        for b in others:
            out.append(Item("network", f"tailscale funnel, port {b['port']}", "on", "off - nothing else is public",
                            manual=f"tailscale funnel --https={b['port']} off"))
        return out

    def _tools(self) -> list[Item]:
        """Godot as the coordinator's machine file names it and its projects want; the harness CLIs' versions."""
        cfg, s, out = self.settings, self.system, []
        if cfg is None:
            return out
        machine = self.layout.state / ".config" / "devultest" / "machine.toml"
        if not machine.is_file():
            out.append(Item("tools", self.layout.real(machine), "missing", "this machine's name and its Godot",
                            manual="write it as user devul: name = \"vps-linux\", godot = \"/opt/godot/<version>/godot\", jobs = 2"))
            return out
        try:
            godot = str(tomllib.loads(machine.read_text(encoding="utf-8")).get("godot", ""))
        except tomllib.TOMLDecodeError as e:
            return out + [Item("tools", self.layout.real(machine), f"unreadable: {e}", "TOML", manual="correct it")]
        wants = set()
        for name in cfg.projects:
            checkout = self.layout.state / "checkouts" / name
            text = s.run(["git", "-c", f"safe.directory={checkout}", "-C", str(checkout), "show",
                          "origin/HEAD:devultest.toml"], check=False).stdout if checkout.exists() else ""
            try:
                version = tomllib.loads(text).get("project", {}).get("godot")
            except tomllib.TOMLDecodeError:
                version = None
            if version:
                wants.add(str(version))
        said = s.run([godot, "--headless", "--version"], check=False) if godot else None
        got = said.stdout.strip() if said is not None and said.returncode == 0 else ""
        for version in sorted(wants):
            if not got.startswith(version):
                out.append(Item("tools", f"Godot {version}", got or f"not found at {godot or '(no godot in the machine file)'}",
                                f"{version} at {godot}", manual=f"install Godot {version} (standard, Linux) and name it in the machine file"))
        if got:
            out.append(Item("tools", "Godot", got, "", info=True))
        for harness in sorted({p.harness for p in cfg.profiles.values()}):
            if cfg.fleet is None or harness not in PINS:
                continue
            pin, package = PINS[harness]
            binary = self._binary(harness)
            got = self._version(binary)
            if got == pin:
                out.append(Item("tools", harness, got, "", info=True))
            elif harness == "codex":
                out.append(Item("tools", f"{harness} at {binary}", got or "not found", f"{pin}, as this release pins it",
                                lambda: self._install_harness("codex")))
            else:
                out.append(Item("tools", f"{harness} at {binary}", got or "not found", f"{pin}, as this release pins it",
                                manual=f"npm install -g {package}@{pin}  (then the sandbox checks and trial again)"))
        return out

    def _binary(self, harness: str) -> Path:
        from .coordinator import harnesses
        assert self.settings is not None and self.settings.fleet is not None
        return self.layout.at(str(harnesses.get(harness).binary(self.settings.fleet)))

    def _version(self, binary: Path) -> str:
        """What a harness CLI says its version is - '' if it does not run, or is not there."""
        try:
            said = self.system.run([str(binary), "--version"], check=False)
        except OSError:
            return ""
        found = re.search(r"\d+\.\d+\.\d+[\w.-]*", said.stdout or "") if said.returncode == 0 else None
        return found.group(0) if found else ""

    def _install_harness(self, harness: str) -> None:
        """A pinned CLI into its own folder, then `current` pointed at it in one step (221): its
        package downloaded, its sha512 checked against the one this release pins before anything is
        unpacked, unpacked with the safe filter (no links out, no devices, no setuid) beside the
        others, and only then moved into place."""
        version, pin = PINS[harness][0], DOWNLOADS[harness]
        if platform.machine().lower() not in pin["machines"]:
            raise Refused(f"{harness} is pinned for {', '.join(pin['machines'])} - this machine is {platform.machine()}")
        home = self.layout.at(HARNESS_HOME) / harness
        target = home / version
        home.mkdir(parents=True, exist_ok=True)
        if not (target / pin["binary"]).is_file():
            archive, part = home / f".{version}.tgz", home / f".{version}.part"
            shutil.rmtree(part, ignore_errors=True)
            try:
                self.system.fetch(pin["url"], archive)
                digest = hashlib.sha512()
                with archive.open("rb") as f:
                    for block in iter(lambda: f.read(1 << 20), b""):
                        digest.update(block)
                got = "sha512-" + base64.b64encode(digest.digest()).decode()
                if got != pin["sha512"]:
                    raise Refused(f"{pin['url']} does not match the sha512 this release pins - nothing installed")
                part.mkdir()
                with tarfile.open(archive, "r:gz") as tar:
                    tar.extractall(part, filter="data")
                if not (part / pin["binary"]).is_file():
                    raise Refused(f"{pin['url']} holds no {pin['binary']} - nothing installed")
                shutil.rmtree(target, ignore_errors=True)
                os.replace(part, target)
            finally:
                archive.unlink(missing_ok=True)
                shutil.rmtree(part, ignore_errors=True)
        tmp = home / ".current"
        if tmp.is_symlink() or tmp.exists():
            tmp.unlink()
        os.symlink(version, tmp)
        os.replace(tmp, home / "current")

    def _checks(self) -> list[Item]:
        """The sandbox checks and edit trial, passed on the units as they are now (158, 179)."""
        cfg = self.settings
        if cfg is None or cfg.fleet is None or not cfg.fleet.require_sandbox_check:
            return []
        try:
            from .coordinator import sandbox, trial
        except ImportError as e:
            return [Item("checks", "sandbox checks", f"cannot be read here ({e.name} missing)", "", info=True)]
        out, cli = [], f"runuser -u devul -- {self.layout.real(self.layout.venv)}/bin/devultest fleet sandbox-check"
        ok, why = sandbox.passed(cfg, sandbox.RUN_KEY, sandbox.RUN)
        if not ok:
            out.append(Item("checks", "the run unit's sandbox check", why, "passed", manual=f"{cli} --unit run"))
        for harness in sorted({p.harness for p in cfg.profiles.values() if p.enabled}):
            ok, why = sandbox.passed(cfg, harness)
            if not ok:
                out.append(Item("checks", f"{harness}'s sandbox check", why, "passed", manual=f"{cli} --harness {harness}"))
            ok, why = trial.passed(cfg, harness)
            if not ok:
                profile = next(p.name for p in cfg.profiles.values() if p.enabled and p.harness == harness)
                out.append(Item("checks", f"{harness}'s edit trial", why, "passed", manual=f"{cli} --trial --profile {profile}"))
        return out

    # --- doing it -------------------------------------------------------------------------------

    def report(self, items: list[Item]) -> None:
        if not [i for i in items if not i.info]:
            self.out(f"devultest {__version__}: the machine is as this release expects")
        area = None
        for i in items:
            if i.area != area:
                area = i.area
                self.out(f"{area}:")
            if i.info:
                self.out(f"  {i.what}: {i.now}")
                continue
            how = "install fixes it" if i.fix else "yours to do"
            self.out(f"  {i.what}: {i.now}" + (f" - want {i.want}" if i.want else "") + f" ({how})")
            if i.manual:
                self.out(f"      {i.manual}")

    def install(self, yes: bool = False) -> int:
        self._require_root()
        self._changed, self._started, self._restart, self._kept_dir = set(), set(), False, None
        items = self.check()
        self.report(items)
        fixes = [i for i in items if i.fix]
        if not fixes:
            return 0 if not [i for i in items if not i.info] else 1
        if not yes and not self.system.confirm(f"make these {len(fixes)} change(s)?"):
            self.out("nothing changed")
            return 1
        for i in fixes:
            assert i.fix is not None
            i.fix()
            self.out(f"  done: {i.what}")
        self._apply_services()
        if self._changed & set(CHECKED):
            self.out("the agent or run unit changed: their sandbox checks and the edit trial are asked for again")
        left = [i for i in self.check() if not i.info]
        self.out("left to do:" if left else "the machine is now as this release expects")
        self.report(left) if left else None
        return 0 if not left else 1

    def _apply_services(self) -> None:
        s = self.system
        if any(n.endswith(".service") for n in self._changed):
            s.run(["systemctl", "daemon-reload"])
        for name in SERVICES:
            if name in self._started:
                s.run(["systemctl", "enable", "--now", name])
            elif self._restart or name in self._changed:
                s.run(["systemctl", "restart", name])

    def _kept(self) -> Path:
        """This run's copies of the files it replaces - what a rollback puts back."""
        kept = getattr(self, "_kept_dir", None)
        if kept is None:
            kept = self._kept_dir = self.layout.backups / f"{_stamp()}-files"
            kept.mkdir(parents=True, exist_ok=True)
            os.chmod(kept, 0o700)
        return kept

    def _require_root(self) -> None:
        if not self.system.is_root():
            raise Refused("devultest host changes the machine - run it as root (sudo)")

    # --- upgrading ------------------------------------------------------------------------------

    def upgrade(self, tag: str, wait: int = WAIT_MINUTES, stop: bool = False, yes: bool = False) -> int:
        """Fetch the tag, build its venv beside this one, and hand over to that version's `host switch`
        - so a release carries its own upgrade steps."""
        self._require_root()
        L, s = self.layout, self.system
        m = TAG.match(tag)
        if not m:
            raise Refused(f"'{tag}' is not a release tag (vX.Y.Z)")
        version = m.group(1)
        s.run(["git", "-C", str(L.src), "fetch", "--quiet", "--tags", "origin"])       # never --force: a tag does not move
        commit = s.run(["git", "-C", str(L.src), "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
                       check=False).stdout.strip()
        if not commit:
            raise Refused(f"no tag {tag} on {REPO}")
        current = Path(os.readlink(L.venv)).name if L.venv.is_symlink() else None
        if current is None:
            raise Refused(f"{L.real(L.venv)} is not a link - run `devultest host install` first")
        self.out(f"{tag} is commit {commit[:7]} - compare it with GitHub's. From {current} to {version}.")
        if current == version:
            self.out("already running it")
            return 0
        if not yes and not s.confirm(f"upgrade to {version}?"):
            self.out("nothing changed")
            return 1
        s.run(["git", "-C", str(L.src), "-c", "advice.detachedHead=false", "checkout", "--quiet", tag])
        self.out(f"building {L.real(L.venvs)}/{version} ...")
        self._build(version)
        argv = [str(L.venvs / version / "bin" / "devultest"), "host", "switch", "--to", version, "--wait", str(wait),
                "--yes"] + (["--stop"] if stop else [])
        return s.exec(argv)

    def switch(self, to: str, wait: int = WAIT_MINUTES, stop: bool = False) -> int:
        """From the version running now to this one: drain and wait, back up, point the venv here,
        install this release's units and rules, restart, check its health - put everything back if it
        is not healthy - and, if the agent or run unit changed, run the sandbox checks and trial again."""
        self._require_root()
        L, s = self.layout, self.system
        if to != __version__:
            raise Refused(f"this is devultest {__version__} - switch to {to} with {L.real(L.venvs)}/{to}/bin/devultest")
        if not L.venv.is_symlink():
            raise Refused(f"{L.real(L.venv)} is not a link - run `devultest host install` first")
        staged = self.staged.exists()
        if staged:
            self._source, self._settings, self._settings_error = self.staged, None, None
        if self.settings is None:
            hint = "" if staged else (f" - if this release needs config changes, put them in {L.real(self.staged)} "
                                      f"and keep {L.real(self.config)} as the running version reads it")
            raise Refused(f"{L.real(self._source or self.config)} does not load with {to}: {self._settings_error}"
                          f"{hint} - nothing changed")
        previous = Path(os.readlink(L.venv)).name
        if previous == to:
            self.out(f"already running {to}")
            return 0
        said = self._loads(previous, self.config)
        if said:
            raise Refused(f"the running {previous} cannot read {L.real(self.config)}: {said} - it must, to drain and "
                          f"to come back if {to} is not healthy. Put {to}'s config changes in {L.real(self.staged)} "
                          "instead - nothing changed")
        if staged:
            self.out(f"{L.real(self.staged)} goes in place with {to}")
        self._changed, self._started, self._restart, self._kept_dir, self._swapped = set(), set(), False, None, False
        was_drained = self._fleet_state(previous)["drained"]
        if not was_drained:
            self._fleet(previous, "drain")
        busy = self._wait_idle(previous, wait, stop)
        if busy:
            if not was_drained:
                self._fleet(previous, "resume")
            raise Refused(f"{busy} still running after {wait} minutes - nothing changed; ask again later, or with --stop")
        kept = self._backup(previous)
        self.out(f"database and files kept in {L.real(kept)}")
        try:
            if staged:
                self._swap_config()
            self._link(to)
            for name in sorted(p.name for p in (SYSTEM / "units").iterdir()) + sorted(p.name for p in (SYSTEM / "polkit").iterdir()):
                folder = L.units if name.endswith(".service") else L.polkit
                want = self.expected(name)
                if want is not None and (not (folder / name).is_file() or (folder / name).read_text(encoding="utf-8") != want):
                    self._write_file(folder / name, want)
            if any(n.endswith(".service") for n in self._changed):
                s.run(["systemctl", "daemon-reload"])
            for name in SERVICES:
                s.run(["systemctl", "restart", name])
            healthy = self._healthy(to)
        except Refused as e:
            healthy, why = None, str(e)
        else:
            why = f"/health did not answer {to} within {HEALTH_SECONDS} s"
        if not healthy:
            self._rollback(previous, kept)
            raise Refused(f"the upgrade to {to} was put back - {why}. The fleet stays drained; {previous} runs again")
        self.out(f"devultest {to} is running")
        if self._changed & set(CHECKED) or [i for i in self._checks() if not i.info]:
            self.out("a unit or a harness changed - the sandbox checks and the edit trial again:")
            if not self._recheck():
                self.out("a check did not pass - the fleet stays drained until it does (`fleet resume` after)")
                return 1
        if not was_drained:
            self._fleet(to, "resume")
        self.out(f"upgraded from {previous} to {to}")
        return 0

    def _loads(self, version: str, path: Path) -> str:
        """'' if a version's own settings.load reads a config - else what it says. Read as the
        coordinator's user, as the coordinator would; nothing is changed."""
        done = self.system.run([str(self.layout.venvs / version / "bin" / "python"), "-I", "-c", LOADS, str(path)],
                               as_user="devul", check=False)
        return "" if done.returncode == 0 else ((done.stdout or done.stderr).strip().splitlines() or ["(no reason given)"])[-1]

    def _swap_config(self) -> None:
        """The staged config in place, in one step - the one it replaces is in the backup already."""
        self.system.chown(self.staged, "root", "root")
        os.chmod(self.staged, 0o644)
        os.replace(self.staged, self.config)
        self._swapped = True

    def _fleet(self, version: str, command: str, *more: str, check: bool = True) -> subprocess.CompletedProcess:
        return self.system.run([str(self.layout.venvs / version / "bin" / "devultest"), "fleet", "--config",
                                str(self.config), command, *more], as_user="devul", check=check)

    def _fleet_state(self, version: str) -> dict:
        """Read as the coordinator's own user - root never opens its database for writing."""
        script = ("import json, sqlite3, sys; db = sqlite3.connect(sys.argv[1]); "
                  "q = lambda s: db.execute(s).fetchone()[0]; "
                  "print(json.dumps({'drained': q(\"SELECT count(*) FROM fleet_state WHERE key = 'drained' AND value = '1'\") > 0, "
                  "'leases': q(\"SELECT count(*) FROM leases WHERE status IN ('starting', 'running')\"), "
                  "'runs': q(\"SELECT count(*) FROM requests WHERE status IN ('queued', 'running')\")}))")
        done = self.system.run([str(self.layout.venvs / version / "bin" / "python"), "-I", "-c", script,
                                str(self.database)], as_user="devul")
        return json.loads(done.stdout)

    def _wait_idle(self, version: str, wait: int, stop: bool) -> str:
        """'' once no lease or run is going; else what still is, after `wait` minutes."""
        deadline = time.monotonic() + wait * 60
        stopped = False
        while True:
            now = self._fleet_state(version)
            if now["leases"] == 0 and now["runs"] == 0:
                return ""
            if stop and not stopped:
                self._fleet(version, "stop")
                stopped = True
                deadline = time.monotonic() + 60
            if time.monotonic() >= deadline:
                return f"{now['leases']} lease(s) and {now['runs']} run(s)"
            self.out(f"  waiting: {now['leases']} lease(s), {now['runs']} run(s) still going")
            self.system.sleep(10)

    def _backup(self, version: str) -> Path:
        """The database, copied while the coordinator runs (SQLite's online backup), and the unit and
        rule files as they are - what a rollback puts back."""
        L = self.layout
        kept = self._kept()
        target = kept / f"coordinator-{version}.db"
        source = sqlite3.connect(f"file:{self.database}?mode=ro", uri=True)
        copy = sqlite3.connect(target)
        try:
            source.backup(copy)
        finally:
            copy.close()
            source.close()
        os.chmod(target, 0o600)
        for folder, names in ((L.units, [p.name for p in (SYSTEM / "units").iterdir()]),
                              (L.polkit, [p.name for p in (SYSTEM / "polkit").iterdir()])):
            for name in names:
                if (folder / name).is_file():
                    shutil.copy2(folder / name, kept / name)
        shutil.copy2(self.config, kept / self.config.name)
        (kept / "previous").write_text(version + "\n", encoding="utf-8")
        return kept

    def _healthy(self, version: str) -> bool:
        assert self.settings is not None
        url = f"http://127.0.0.1:{self.settings.port}/health"
        deadline = time.monotonic() + HEALTH_SECONDS
        while time.monotonic() < deadline:
            said = self.system.health(url)
            if said and said.get("version") == version and said.get("status") == "ok":
                return True
            self.system.sleep(2)
        return False

    def _rollback(self, previous: str, kept: Path) -> None:
        L, s = self.layout, self.system
        self.out(f"putting {previous} back ...")
        for name in SERVICES:
            s.run(["systemctl", "stop", name], check=False)
        self._link(previous)
        for folder, names in ((L.units, [p.name for p in (SYSTEM / "units").iterdir()]),
                              (L.polkit, [p.name for p in (SYSTEM / "polkit").iterdir()])):
            for name in names:
                if (kept / name).is_file():
                    shutil.copy2(kept / name, folder / name)
                elif name in self._changed:
                    (folder / name).unlink(missing_ok=True)
        s.run(["systemctl", "daemon-reload"], check=False)
        if self._swapped:                               # the staged config back where it was, the old in place
            os.replace(self.config, self.staged)
            shutil.copy2(kept / self.config.name, self.config)
            self.out(f"{L.real(self.config)} is {previous}'s again; {L.real(self.staged)} waits as it was")
        database = self.database
        for extra in (Path(f"{database}-wal"), Path(f"{database}-shm")):
            extra.unlink(missing_ok=True)
        shutil.copyfile(kept / f"coordinator-{previous}.db", database)
        s.chown(database, "devul", "devul")
        os.chmod(database, 0o640)
        for name in SERVICES:
            s.run(["systemctl", "start", name], check=False)
        self.out(f"{previous} is back" if self._healthy(previous) else f"{previous} is back, but /health does not answer it - look at journalctl -u devultest-coordinator")

    def _recheck(self) -> bool:
        cfg, ok = self.settings, True
        assert cfg is not None
        steps = [["--unit", "run"]]
        for harness in sorted({p.harness for p in cfg.profiles.values() if p.enabled}):
            profile = next(p.name for p in cfg.profiles.values() if p.enabled and p.harness == harness)
            steps += [["--harness", harness], ["--trial", "--profile", profile]]
        for step in steps:
            done = self._fleet(__version__, "sandbox-check", *step, check=False)
            passed = done.returncode == 0
            ok = ok and passed
            self.out(f"  sandbox-check {' '.join(step)}: {'passed' if passed else 'FAILED'}")
            if not passed:
                self.out("    " + "\n    ".join((done.stdout or done.stderr).strip().splitlines()[-15:]))
        return ok


    # --- adding an agent (208, 220) ---------------------------------------------------------------

    def agent_add(self, name: str, harness_name: str, auth: str = "api-key", budget: float = 1.0,
                  minutes: int = 20, wait: int = WAIT_MINUTES, yes: bool = False) -> int:
        """A profile of its own in profiles.d, proven before it works: the harness CLI at the version
        this release pins, the provider's key asked for without echo, the model chosen from what the key
        may call and priced, the profile written disabled - then, with the fleet drained and the
        coordinator restarted on it, the harness's sandbox check and an edit trial with this profile.
        Enabled only if both pass; else it stays disabled, and the fleet resumes without it."""
        from .coordinator import harnesses
        from .coordinator import settings as coordinator_settings
        self._require_root()
        L, s, cfg = self.layout, self.system, self.settings
        if cfg is None or cfg.fleet is None:
            raise Refused(f"{L.real(self.config)} does not load, or has no [fleet]: {self._settings_error or ''}")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", name):
            raise Refused(f"'{name}' - a profile's name is lowercase letters, digits and '-'")
        if harness_name not in harnesses.HARNESSES or harness_name not in PINS:
            raise Refused(f"harness '{harness_name}' - one of {', '.join(h for h in harnesses.HARNESSES if h in PINS)}")
        harness = harnesses.get(harness_name)
        if auth not in harness.auths:
            raise Refused(f"{harness_name} takes auth {' or '.join(harness.auths)}")
        file = L.etc / "profiles.d" / f"{name}.toml"
        if name in cfg.profiles or file.exists():
            raise Refused(f"there is a profile called '{name}' already")
        if not 0 < budget <= 20 or not 1 <= minutes <= 50:
            raise Refused("a budget from $0.01 to $20 a lease, and 1 to 50 minutes")
        pin, package = PINS[harness_name]
        binary = self._binary(harness_name)
        got = self._version(binary)
        if got != pin:
            if harness_name != "codex":
                raise Refused(f"{harness_name} at {binary} is {got or 'not installed'} - install {pin} first: "
                              f"npm install -g {package}@{pin}")
            self.out(f"installing {harness_name} {pin} into {L.real(L.at(HARNESS_HOME))}/{harness_name}/{pin} - its pinned "
                     "package, checked by sha512 ...")
            self._install_harness(harness_name)
            if self._version(binary) != pin:
                raise Refused(f"{harness_name} at {binary} still does not say {pin} - nothing else changed")
        key = L.at(PROVIDER_KEYS[harness.provider])
        if auth == "api-key" and not (key.is_file() and key.stat().st_size > 0):
            self.out(f"{harness.provider}'s API key goes to {L.real(key)}, readable only by the model proxy")
            self._write_secret(key, "root", "devul-proxy", 0o640, "line")
        models = [m for m in self._models(harness.provider) if harness.canonical(m) is not None]
        if not models:
            raise Refused(f"the key lists no {harness.family} model this harness can run")
        self.out("the models this key may call:")
        for i, model in enumerate(models, 1):
            self.out(f"  {i:>3}  {model}")
        chosen = s.ask("the model for this profile (its name or number)").strip()
        model = models[int(chosen) - 1] if chosen.isdigit() and 0 < int(chosen) <= len(models) else chosen
        if model not in models:
            raise Refused(f"'{model}' is not one this key lists - nothing changed")
        canonical = harness.canonical(model) or model
        text = (f"[profiles.{name}]\nharness = {json.dumps(harness_name)}\nmodel = {json.dumps(model)}\n"
                f"auth = {json.dumps(auth)}\nbudget_usd = {budget}\ntime_minutes = {minutes}\nenabled = false\n")
        if auth == "api-key" and canonical not in cfg.prices:
            self.out(f"its price, in USD per million tokens, from {harness.provider}'s pricing page:")
            prices = {what: self._price(f"  {what}") for what in ("input", "cached", "output")}
            text += (f"\n[prices.{json.dumps(canonical)}]\n" +
                     "".join(f"{what} = {value}\n" for what, value in prices.items()))
        self._write_text(file, text)
        try:
            coordinator_settings.load(self.config)
        except SetupError as e:
            file.unlink()
            raise Refused(f"the profile would not load: {e} - nothing changed") from None
        self.out(f"wrote {L.real(file)}, disabled")
        if not yes and not s.confirm(f"drain the fleet, restart the coordinator and check {name} now?"):
            self.out(f"{L.real(file)} stays, disabled - run agent add again to check it, after removing it")
            return 1
        current = Path(os.readlink(L.venv)).name if L.venv.is_symlink() else __version__
        was_drained = self._fleet_state(current)["drained"]
        if not was_drained:
            self._fleet(current, "drain")
        try:
            busy = self._wait_idle(current, wait, False)
            if busy:
                raise Refused(f"{busy} still running after {wait} minutes - {L.real(file)} is written, disabled; "
                              "run agent add again later, or remove it")
            self._restart_coordinator(current)
            passed = True
            for step in (["--harness", harness_name], ["--trial", "--profile", name]):
                done = self._fleet(current, "sandbox-check", *step, check=False)
                ok = done.returncode == 0
                passed = passed and ok
                self.out(f"  sandbox-check {' '.join(step)}: {'passed' if ok else 'FAILED'}")
                self.out("    " + "\n    ".join((done.stdout or done.stderr).strip().splitlines()[-15:]))
                if not ok:
                    break
            if not passed:
                self.out(f"{name} stays disabled - {L.real(file)} is kept; correct what failed and run the check again, "
                         "then set enabled = true")
                return 1
            self._write_text(file, text.replace("enabled = false", "enabled = true", 1))
            self._restart_coordinator(current)
            self.out(f"{name} is enabled: {harness_name} {pin}, {model}")
            return 0
        finally:
            if not was_drained:
                self._fleet(current, "resume", check=False)

    def _models(self, provider: str) -> list[str]:
        """The models the provider's key may call, asked as the proxy's user - the key never leaves it."""
        L = self.layout
        done = self.system.run([str(L.venv / "bin" / "python"), "-I", "-c", MODELS, provider,
                                PROVIDER_KEYS[provider], UPSTREAMS[provider]], as_user="devul-proxy", check=False)
        try:
            found = json.loads(done.stdout)
        except ValueError:
            found = None
        if done.returncode != 0 or not isinstance(found, list):
            raise Refused(f"{provider} did not list the models for this key - "
                          f"{(done.stderr or done.stdout).strip().splitlines()[-1:] or ['no answer']}")
        return [str(m) for m in found]

    def _price(self, what: str) -> float:
        given = self.system.ask(what)
        try:
            value = float(given)
        except ValueError:
            raise Refused(f"'{given}' is not a price - nothing changed") from None
        if not 0 <= value < 1000:
            raise Refused(f"{value} is not a price per million tokens - nothing changed")
        return value

    def _write_text(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.new")
        tmp.write_text(text, encoding="utf-8")
        self.system.chown(tmp, "root", "root")
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)

    def _restart_coordinator(self, version: str) -> None:
        self.system.run(["systemctl", "restart", "devultest-coordinator.service"])
        if not self._healthy(version):
            raise Refused(f"the coordinator did not answer /health as {version} after the restart - "
                          "look at journalctl -u devultest-coordinator")


# --- pieces ----------------------------------------------------------------------------------------

def _provider(harness: str) -> str | None:
    from .coordinator import harnesses
    return harnesses.HARNESSES[harness].provider if harness in harnesses.HARNESSES else None

def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _difference(now: str, want: str) -> str:
    """What changes, in a line or two - whitespace made visible when that is all it is."""
    lines = [l for l in difflib.unified_diff(now.splitlines(), want.splitlines(), lineterm="", n=0)
             if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    if not lines:
        return "differs only in line endings or the last newline"
    shown = [repr(l) if l != l.rstrip() or "\t" in l else l for l in lines[:6]]
    return "differs: " + " | ".join(shown) + (f" | … {len(lines) - 6} more" if len(lines) > 6 else "")


def _serve_blocks(text: str) -> list[dict]:
    """`tailscale serve status` as blocks: the port, whether Funnel is on, where it proxies."""
    blocks, current = [], None
    for line in text.splitlines():
        m = re.match(r"^https://[^\s/:]+(?::(\d+))?\s+\((tailnet only|Funnel on)\)", line.strip())
        if m:
            current = {"port": int(m.group(1) or 443), "funnel": m.group(2) == "Funnel on", "proxy": ""}
            blocks.append(current)
        elif current is not None and "proxy" in line:
            current["proxy"] += line.strip() + " "
    return blocks


def main(args) -> int:
    host = Host(config=args.config)
    match args.host_command:
        case "check":
            items = host.check()
            host.report(items)
            return 0 if not [i for i in items if not i.info] else 1
        case "install":
            return host.install(args.yes)
        case "upgrade":
            return host.upgrade(args.tag, args.wait, args.stop, args.yes)
        case "switch":
            return host.switch(args.to, args.wait, args.stop)
        case "agent":
            return host.agent_add(args.name, args.harness, args.auth, args.budget, args.minutes, args.wait, args.yes)
    return 1
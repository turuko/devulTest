"""Harnesses (122): what the coordinator knows of each agent CLI it can start - how to call it, what
its environment holds, which of its files to keep and remove, and how to read how it ended. Claude
Code is the first, OpenAI's Codex the second family (209); another is another adapter here, and a
profile that names it."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from . import untrusted

if TYPE_CHECKING:
    from .settings import FleetSettings, Profile


@dataclass(frozen=True)
class Lease:
    """One lease's folder: what every harness gets, whatever it is."""
    root: Path
    prompt: str
    token: str = ""                     # the lease's own token: MCP, and the model proxy in place of a key
    edits: bool = False                 # may the agent change its worktree (168)
    guarded: tuple[str, ...] = ()       # worktree paths no edit may touch (167)
    
    @property
    def private(self) -> Path:          # spec, MCP config, credentials - never the agent's to read
        return self.root / "private"

    @property
    def worktree(self) -> Path:         # the project at the item's commit, read-only
        return self.root / "worktree"


@dataclass(frozen=True)
class Outcome:
    cost_usd: float | None
    said: str                           # its result text, else the end of its stderr - for the reason
    out_of_credits: bool                # a billing error: the profile moves onto its fallback


class Harness(Protocol):
    name: str
    family: str                         # the model family it runs - what agreement is measured across
    provider: str                       # whose API it calls - the model proxy's route for it (211)
    folders: tuple[str, ...]            # its own folders in the lease: made writable, removed after
    transcript: str                     # a glob under the lease folder: the newest match is kept
    trial_steps: tuple[str, str]        # how the edit trial asks it to create a file and to search (218)
    trial_label: str                    # the trial's row for the tools it was asked to use
    trial_wanted: tuple[str, ...]       # what `used` must hold for that row to pass
    auths: tuple[str, ...]              # the ways of paying it takes

    def canonical(self, model: str) -> str | None: ...

    def binary(self, fleet: FleetSettings) -> Path: ...

    def argv(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> list[str]: ...

    def env(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]: ...

    def private_files(self, lease: Lease) -> dict[str, str]: ...

    def lease_files(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]: ...

    def tools(self, edits: bool) -> str: ...

    def output(self, root: Path) -> dict: ...

    def used(self, root: Path) -> set[str]: ...

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome: ...


class ClaudeCode:
    name: str = "claude-code"
    family: str = "anthropic"
    provider: str = "anthropic"
    folders: tuple[str, ...] = ("claude", "home")
    transcript: str = "claude/projects/**/*.jsonl"
    trial_steps: tuple[str, str] = ("With your Write tool, create", "With your Grep tool, search")
    trial_label: str = "it had its Write and Grep tools, and used them"
    trial_wanted: tuple[str, ...] = ("Write", "Grep")
    auths: tuple[str, ...] = ("api-key", "subscription")
    MODELS = ("fable", "opus", "sonnet", "haiku")      # an alias, or the line inside a full id
    DISALLOWED = ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Task")
    CREDIT = re.compile(r"credit balance|insufficient (?:credit|funds)|billing", re.I)
    
    def binary(self, fleet: FleetSettings) -> Path:
        return fleet.claude
    
    def private_files(self, lease: Lease) -> dict[str, str]:
        """Its settings, for a lease that edits: no write outside the working directory."""
        if not lease.edits:
            return {}
        return {"settings.json": json.dumps({"permissions": {"blockWritesOutsideWorkingDirectories": True}})}
    
    def canonical(self, model: str) -> str | None:
        """`opus`, `claude-opus-5-5` and `Claude Opus 5.5` are one model to the check rule and
        the statistics: the line's name, or None if this is not one of this harness's models."""
        found = [m for m in self.MODELS if m in model.lower()]
        return found[0] if len(found) == 1 else None

    def argv(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> list[str]:
        """Headless, with only the coordinator's tools: no shell, no web, and no reads of its own
        credentials or config (119); edits only when the lease's work asks for them (138, 168) - its
        own Edit and Write, allowed in the worktree, denied under the guarded paths and its own
        folders, and kept inside the working directory by its settings. The unit's mounts hold whatever these rules miss (147). Never --bare: bare mode offers only shell,
        Read and Edit - no Write, Glob or Grep; what it would skip is absent anyway (a fresh config folder, a
        worktree stripped of .claude/ and .mcp.json, --strict-mcp-config). Glob and Grep are named, which is
        what offers them on Linux."""
        api = profile.auth == "api-key"
        disallowed = [t for t in self.DISALLOWED if not (lease.edits and t in ("Edit", "Write"))]
        allowed = ["mcp__devultest__*", "Glob", "Grep"] + ([_edit(lease.worktree), "Write"] if lease.edits else [])
        denied = [*disallowed, _read(lease.private), _read(lease.root / "claude"), "Read(//proc/**)", "Read(//etc/**)"]
        if lease.edits:
            denied += [_edit(lease.private), _edit(lease.root / "claude"), _edit(lease.root / "home"),
                       *(_edit(lease.worktree / g, whole=False) for g in lease.guarded)]
        argv = [str(self.binary(fleet)),
            "-p", lease.prompt, "--model", profile.model,
            "--mcp-config", str(lease.private / "mcp.json"), "--strict-mcp-config",
            "--permission-mode", "dontAsk",
            "--allowedTools", *allowed,
            "--disallowedTools", *denied,
            "--max-turns", str(profile.max_turns), "--output-format", "json"]
        if lease.edits:
            argv += ["--settings", str(lease.private / "settings.json")]
        if api:
            argv += ["--max-budget-usd", f"{profile.budget_usd:.2f}"]
        return argv

    def env(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]:
        """The model reached through the coordinator's proxy, with the lease token where the key would
        be - no credential enters the unit (155). A subscription keeps its own token until its
        injection is proven (`[fleet] subscription_via_proxy`)."""
        api = profile.auth == "api-key"
        common = {"CLAUDE_CONFIG_DIR": str(lease.root / "claude"), "HOME": str(lease.root / "home"),
                  "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
                  "NO_PROXY": "127.0.0.1,localhost"}
        if api or fleet.subscription_via_proxy:
            if not lease.token:
                raise ValueError(f"lease for profile {profile.name} has no token for the model proxy")
            return {**common, "ANTHROPIC_BASE_URL": f"{fleet.model_proxy.rstrip('/')}/{self.provider}",
                    "ANTHROPIC_API_KEY" if api else "CLAUDE_CODE_OAUTH_TOKEN": lease.token}
        if fleet.oauth_token_file is None:
            raise ValueError(f"profile {profile.name} has no credentials file")
        return {**common, "CLAUDE_CODE_OAUTH_TOKEN": fleet.oauth_token_file.read_text(encoding="utf-8").strip(),
                "HTTPS_PROXY": fleet.proxy, "HTTP_PROXY": fleet.proxy}

    def lease_files(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]:
        return {}

    def tools(self, edits: bool) -> str:
        """Its own tools, for the lease's brief (218)."""
        return ("- Your own tools: Read, Write, Edit, Glob and Grep - no shell, no web." if edits else
                "- Your own tools: Read, Glob and Grep - no shell, no edits, no web.")

    def output(self, root: Path) -> dict:
        """`claude -p --output-format json`'s one object: `result`, `subtype`, `total_cost_usd`."""
        return untrusted.read_json(root / "output.json", 4 << 20) or {}

    def used(self, root: Path) -> set[str]:
        """The tools it called, from its own transcript - hostile input, as any file a unit wrote. It
        speaks for the harness's tools only, never for what the coordinator judges from its records."""
        names: set[str] = set()
        for entry in _jsonl(root / "transcript.jsonl", 32 << 20):
            content = (entry.get("message") or {}).get("content")
            for part in content if isinstance(content, list) else []:
                if isinstance(part, dict) and part.get("type") == "tool_use" and isinstance(part.get("name"), str):
                    names.add(part["name"])
        return names

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome:
        result = str(output.get("result") or "")
        said = (output.get("subtype") or "") + (": " + result[:300] if result
                                                 else (": " + stderr.strip()[-300:] if stderr.strip() else ""))
        credits = auth == "api-key" and bool(self.CREDIT.search(f"{result} {stderr}"))
        return Outcome(output.get("total_cost_usd"), said, credits)


class Codex:
    """OpenAI's Codex CLI (209, 210, 215): `codex exec`, headless, configured by a config.toml the
    coordinator writes into the lease's own Codex home and checked strictly - a key this version does
    not know is an error, never a silent default. Its model through the proxy's /openai/ route with
    the lease token as the key; the coordinator as its MCP server, by the same token; approvals off
    and its own sandbox off (`danger-full-access`) - the unit is the boundary (147); every feature
    that reaches past the lease or changes the binary off. It keeps its shell: reading, searching
    and editing go through it, and the patch is taken by the coordinator as for any harness. Its
    stdout is its event stream (`--json`), kept as `output.json`; its last message in `last.txt`."""
    name: str = "codex"
    family: str = "openai"
    provider: str = "openai"
    folders: tuple[str, ...] = ("codex", "home")
    transcript: str = "codex/sessions/**/*.jsonl"       # none with --ephemeral: its events are output.json
    trial_steps: tuple[str, str] = ("In your shell, create", "In your shell, with grep or rg, search")
    trial_label: str = "it worked through its shell, and searched with it"
    trial_wanted: tuple[str, ...] = ("shell", "search")
    auths: tuple[str, ...] = ("api-key",)                  # OpenAI's API, prepaid (209) - no plan to fall back on
    LAST = "last.txt"
    TOKEN = "DEVULTEST_LEASE_TOKEN"
    OFF = ("apps", "plugins", "remote_plugin", "browser_use", "browser_use_external",
           "in_app_browser", "computer_use", "image_generation", "hooks", "in_app_updates", "daemon_updates",
           "goals")                                   # each reaches past the lease, or changes the binary
    CREDIT = re.compile(r"insufficient_quota|exceeded your current quota|billing", re.I)
    SEARCH = re.compile(r"(?:^|[\s|;&(\"'])(?:rg|grep|git grep)\s")

    def binary(self, fleet: FleetSettings) -> Path:
        return fleet.codex

    def argv(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> list[str]:
        return [str(self.binary(fleet)), "exec", "--json", "-o", str(lease.root / self.LAST), "--ephemeral",
                "--skip-git-repo-check", "--strict-config", "--ignore-rules", "-C", str(lease.worktree),
                lease.prompt]

    def env(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]:
        if not lease.token:
            raise ValueError(f"lease for profile {profile.name} has no token for the model proxy")
        if profile.auth != "api-key":
            raise ValueError(f"profile {profile.name}: Codex pays by API key only")
        return {"CODEX_HOME": str(lease.root / "codex"), "HOME": str(lease.root / "home"), self.TOKEN: lease.token,
                "NO_PROXY": "127.0.0.1,localhost"}

    def private_files(self, lease: Lease) -> dict[str, str]:
        return {}

    def lease_files(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]:
        """Its config, in its own home - which it must be able to write (state, logs)."""
        mcp = f"{fleet.coordinator_url}/mcp"
        lines = [f"model = {_toml(profile.model)}", 'model_provider = "devultest"', 'approval_policy = "never"',
                 'sandbox_mode = "danger-full-access"', 'web_search = "disabled"', "check_for_update_on_startup = false",
                 "", "[model_providers.devultest]", 'name = "devulTest model proxy"',
                 f"base_url = {_toml(fleet.model_proxy.rstrip('/') + '/openai/v1')}", f"env_key = {_toml(self.TOKEN)}",
                 'wire_api = "responses"', "", "[mcp_servers.devultest]", f"url = {_toml(mcp)}",
                 f"bearer_token_env_var = {_toml(self.TOKEN)}", "", "[features]",
                 *(f"{name} = false" for name in self.OFF), "", "[agents]", "enabled = false", "",
                 "[analytics]", "enabled = false", ""]
        return {"codex/config.toml": "\n".join(lines)}

    def tools(self, edits: bool) -> str:
        return ("- Your own tools: a shell in your working directory, to read, search and edit files - no "
                "network but the coordinator; the project's tests run only through test_patch." if edits else
                "- Your own tools: a shell in your working directory, to read and search - change no file; no "
                "network but the coordinator.")

    def output(self, root: Path) -> dict:
        """Its events, as one record: `result` (its last message), `usage` (the last turn's), `error`."""
        found: dict = {"result": untrusted.read_text(root / self.LAST, 64 << 10) or ""}
        for event in _jsonl(root / "output.json", 32 << 20):
            kind = event.get("type")
            item: dict = event["item"] if isinstance(event.get("item"), dict) else {}
            if kind == "turn.completed" and isinstance(event.get("usage"), dict):
                found["usage"] = event["usage"]
            elif kind == "turn.failed":
                failed = event.get("error")
                found["error"] = str((failed.get("message") if isinstance(failed, dict) else None) or "the turn failed")[:500]
            elif kind == "error":
                found["error"] = str(event.get("message") or "")[:500]
            elif kind == "item.completed" and item.get("type") == "agent_message" and not found["result"]:
                found["last"] = str(item.get("text") or "")
        if not found["result"]:
            found["result"] = found.pop("last", "")
        return found

    def used(self, root: Path) -> set[str]:
        """What it did, by its events: `shell`, `search` (a shell grep or rg), `edit` (a file change)."""
        done: set[str] = set()
        for event in _jsonl(root / "output.json", 32 << 20):
            item = event.get("item") if event.get("type") == "item.completed" else None
            if not isinstance(item, dict):
                continue
            if item.get("type") == "command_execution":
                done.add("shell")
                if self.SEARCH.search(" " + str(item.get("command") or "")):
                    done.add("search")
            elif item.get("type") == "file_change":
                done.add("edit")
            elif item.get("type") == "mcp_tool_call":
                done.add(f"mcp:{item.get('tool')}")
        return done

    def canonical(self, model: str) -> str | None:
        """OpenAI's models by their own names - `gpt-…`, `o<n>…`, `codex-…`; None for any other."""
        name = model.strip().lower()
        return name if re.match(r"^(?:gpt-|o\d|codex-)", name) else None

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome:
        error = str(output.get("error") or "")
        result = str(output.get("result") or "")
        said = (f"error: {error[:300]}" if error else result[:300]) or stderr.strip()[-300:]
        credits = auth == "api-key" and bool(self.CREDIT.search(f"{error} {stderr}"))
        return Outcome(None, said, credits)                # its cost is the proxy's count (211)


def _read(folder: Path) -> str:
    return f"Read(//{str(folder).lstrip('/')}/**)"


def _edit(path: Path, whole: bool = True) -> str:
    """An Edit rule for a folder and all under it, or (whole=False) for a path as it is - a rule
    that matches a folder also matches the files under it."""
    return f"Edit(//{str(path).lstrip('/')}" + ("/**)" if whole else ")")


def _jsonl(path: Path, limit: int) -> list[dict]:
    """A JSON Lines file a unit wrote, read as hostile input: its objects, the rest skipped."""
    out = []
    for line in (untrusted.read_text(path, limit) or "").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _toml(text: str) -> str:
    """A TOML basic string - JSON's escapes are TOML's."""
    return json.dumps(text)


_VERSIONS: dict[tuple, str] = {}


def version(harness: Harness, fleet: FleetSettings) -> str:
    """The installed CLI's version, as it says it - part of every sandbox and trial record (221);
    'unknown' if it does not say. Kept while the binary is unchanged."""
    path = harness.binary(fleet)
    try:
        st = os.stat(path)
    except OSError:
        return "not installed"
    key = (str(path), st.st_mtime_ns, st.st_size)
    if key not in _VERSIONS:
        try:
            with tempfile.TemporaryDirectory() as home:          # nothing it writes outlives the question
                done = subprocess.run([str(path), "--version"], capture_output=True, text=True, timeout=30,
                                      env={**os.environ, "DISABLE_AUTOUPDATER": "1", "CODEX_HOME": home,
                                           "CLAUDE_CONFIG_DIR": home}, stdin=subprocess.DEVNULL)
            found = re.search(r"\d+\.\d+\.\d+[\w.-]*", done.stdout) if done.returncode == 0 else None
            _VERSIONS[key] = found.group(0) if found else "unknown"
        except (OSError, subprocess.SubprocessError):
            _VERSIONS[key] = "unknown"
    return _VERSIONS[key]


HARNESSES: dict[str, Harness] = {h.name: h for h in (ClaudeCode(), Codex())}


def get(name: str) -> Harness:
    return HARNESSES[name]


def canonical(model: str | None) -> str | None:
    """A model's name as every harness that knows it would write it; unknown names as written."""
    if model is None:
        return None
    for harness in HARNESSES.values():
        name = harness.canonical(model)
        if name is not None:
            return name
    return model.strip().lower()


def family(harness_label: str | None) -> str | None:
    """The family a result's harness runs, from the label it was recorded with: 'claude-code
    (api-key)', or a self-report such as 'claude-code'."""
    name = (harness_label or "").split(" (")[0].strip()
    return HARNESSES[name].family if name in HARNESSES else None
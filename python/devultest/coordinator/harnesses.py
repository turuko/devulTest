"""Harnesses (122): what the coordinator knows of each agent CLI it can start - how to call it, what
its environment holds, which of its files to keep and remove, and how to read how it ended. Claude
Code is the first; another family's CLI is another adapter here, and a profile that names it."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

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

    def canonical(self, model: str) -> str | None: ...

    def argv(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> list[str]: ...

    def env(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]: ...

    def private_files(self, lease: Lease) -> dict[str, str]: ...

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome: ...


class ClaudeCode:
    name: str = "claude-code"
    family: str = "anthropic"
    provider: str = "anthropic"
    folders: tuple[str, ...] = ("claude", "home")
    transcript: str = "claude/projects/**/*.jsonl"
    MODELS = ("fable", "opus", "sonnet", "haiku")      # an alias, or the line inside a full id
    DISALLOWED = ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Agent", "Task")
    CREDIT = re.compile(r"credit balance|insufficient (?:credit|funds)|billing", re.I)
    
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
        argv = [str(fleet.claude),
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

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome:
        result = str(output.get("result") or "")
        said = (output.get("subtype") or "") + (": " + result[:300] if result
                                                 else (": " + stderr.strip()[-300:] if stderr.strip() else ""))
        credits = auth == "api-key" and bool(self.CREDIT.search(f"{result} {stderr}"))
        return Outcome(output.get("total_cost_usd"), said, credits)


def _read(folder: Path) -> str:
    return f"Read(//{str(folder).lstrip('/')}/**)"


def _edit(path: Path, whole: bool = True) -> str:
    """An Edit rule for a folder and all under it, or (whole=False) for a path as it is - a rule
    that matches a folder also matches the files under it."""
    return f"Edit(//{str(path).lstrip('/')}" + ("/**)" if whole else ")")


HARNESSES: dict[str, Harness] = {h.name: h for h in (ClaudeCode(),)}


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
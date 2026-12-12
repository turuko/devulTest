"""Harnesses (122): what the coordinator knows of each agent CLI it can start - how to call it, what
its environment holds, which of its files to keep and remove, and how to read how it ended. Claude
Code is the first; another family's CLI is another adapter here, and a profile that names it."""
from __future__ import annotations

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
    folders: tuple[str, ...]            # its own folders in the lease: made writable, removed after
    transcript: str                     # a glob under the lease folder: the newest match is kept

    def canonical(self, model: str) -> str | None: ...

    def argv(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> list[str]: ...

    def env(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]: ...

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome: ...


class ClaudeCode:
    name: str = "claude-code"
    family: str = "anthropic"
    folders: tuple[str, ...] = ("claude", "home")
    transcript: str = "claude/projects/**/*.jsonl"
    MODELS = ("fable", "opus", "sonnet", "haiku")      # an alias, or the line inside a full id
    DISALLOWED = ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch")
    CREDIT = re.compile(r"credit balance|insufficient (?:credit|funds)|billing", re.I)
    
    def canonical(self, model: str) -> str | None:
        """`opus`, `claude-opus-5-5` and `Claude Opus 5.5` are one model to the check rule and
        the statistics: the line's name, or None if this is not one of this harness's models."""
        found = [m for m in self.MODELS if m in model.lower()]
        return found[0] if len(found) == 1 else None

    def argv(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> list[str]:
        """Headless, with only the coordinator's tools: no shell, no edits, no web, and no reads of
        its own credentials or config (119). --bare only with an API key - it reads no OAuth token."""
        api = profile.auth == "api-key"
        argv = [str(fleet.claude)] + (["--bare"] if api else []) + [
            "-p", lease.prompt, "--model", profile.model,
            "--mcp-config", str(lease.private / "mcp.json"), "--strict-mcp-config",
            "--permission-mode", "dontAsk",
            "--allowedTools", "mcp__devultest__*",
            "--disallowedTools", *self.DISALLOWED,
            _read(lease.private), _read(lease.root / "claude"), "Read(//proc/**)", "Read(//etc/**)",
            "--max-turns", str(profile.max_turns), "--output-format", "json"]
        if api:
            argv += ["--max-budget-usd", f"{profile.budget_usd:.2f}"]
        return argv

    def env(self, fleet: FleetSettings, profile: Profile, lease: Lease) -> dict[str, str]:
        api = profile.auth == "api-key"
        secret = fleet.api_key_file if api else fleet.oauth_token_file
        if secret is None:
            raise ValueError(f"profile {profile.name} has no credentials file")
        return {"ANTHROPIC_API_KEY" if api else "CLAUDE_CODE_OAUTH_TOKEN": secret.read_text(encoding="utf-8").strip(),
                "HTTPS_PROXY": fleet.proxy, "HTTP_PROXY": fleet.proxy, "NO_PROXY": "127.0.0.1,localhost",
                "CLAUDE_CONFIG_DIR": str(lease.root / "claude"), "HOME": str(lease.root / "home"),
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1"}

    def outcome(self, output: dict, stderr: str, auth: str) -> Outcome:
        result = str(output.get("result") or "")
        said = (output.get("subtype") or "") + (": " + result[:300] if result
                                                 else (": " + stderr.strip()[-300:] if stderr.strip() else ""))
        credits = auth == "api-key" and bool(self.CREDIT.search(f"{result} {stderr}"))
        return Outcome(output.get("total_cost_usd"), said, credits)


def _read(folder: Path) -> str:
    return f"Read(//{str(folder).lstrip('/')}/**)"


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
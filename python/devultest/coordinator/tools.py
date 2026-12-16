"""The coordinator's MCP tools (76): what an agent reads, notes, claims and starts. Each checks its
token's scope, then answers from the same functions as the HTTP routes and the CLI."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Callable
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from starlette.concurrency import run_in_threadpool

from ..errors import Refused
from . import lessons, notes, queries, runs, skills, stats, store, verdicts, work, agents, patch, fixes, reviews
from .settings import Settings

Params = dict[str, str | int | float | bool]
Answer = dict[str, Any]          # a bare `dict` gets no structured output; this does


def register(server: MCPServer, settings: Settings) -> None:

    async def call(scope: str, ask: Callable[[sqlite3.Connection, str], dict]) -> dict:
        token = get_access_token()
        if token is None or scope not in token.scopes:
            raise ToolError(f"this token lacks the '{scope}' scope")

        def answer() -> dict:
            with store.connect(settings.database) as db:
                return ask(db, token.client_id)
        try:
            return await run_in_threadpool(answer)
        except (Refused, queries.BadQuery) as e:
            raise ToolError(str(e)) from e

    def bound_to(item: int | None) -> None:
        """A lease's token works only on its own item."""
        token = get_access_token()
        bound = (token.claims or {}).get("item") if token is not None else None
        if bound is not None and item is not None and item != bound:
            raise ToolError(f"this token belongs to the lease on item #{bound}, not #{item}")

    def which(db: sqlite3.Connection, project: str | None) -> str:
        return queries.project_of(db, settings.projects, project)

    @server.tool()
    async def situation(since: str = "24h", project: str | None = None) -> Answer:
        """Start here. The latest clean run of each branch on each machine; what fails now and
        since when; what awaits acceptance; anything that differs between runs of one commit
        (a finding - the simulation is deterministic); the open work items; what was pushed
        since. `since`: 90m, 24h, 7d or an ISO time."""
        return await call("read", lambda db, me: queries.situation(
            db, which(db, project), queries.since_time(since), work.blind(db, me)))

    @server.tool()
    async def history(key: str, params: Params | None = None, machine: str | None = None,
                      branch: str | None = None, source: str | None = None,
                      include_dirty: bool = False, limit: int = 50, project: str | None = None) -> Answer:
        """A measurement or a check across runs, oldest first, with its notes. A measurement with
        several parameter sets is summarised per set unless `params` names one (e.g. {"seed": 77}).
        A check shows its current streak on each branch and machine. `source`: ci, local or agent.
        Runs made from uncommitted changes are left out unless `include_dirty`."""
        return await call("read", lambda db, me: queries.history(
            db, which(db, project), key, blind=work.blind(db, me), params=params, machine=machine, branch=branch,
            source=source, dirty=include_dirty, limit=max(1, min(limit, 1000))))

    @server.tool()
    async def get_run(run: str, machine: str | None = None, project: str | None = None) -> Answer:
        """One run: where it came from (commit, branch, machine, source, CI link), each suite's
        status and counts, and its notes. `machine` only when two machines share a run id."""
        return await call("read", lambda db, me: queries.get_run(db, which(db, project), run, machine,
                                                                 work.blind(db, me)))

    @server.tool()
    async def get_diff(run: str, suite: str | None = None, machine: str | None = None,
                       project: str | None = None) -> Answer:
        """What a run changed against its machine's baseline, as the runner judged it: newly
        failing and fixed checks, moved measurements with before and after, labels changed,
        renames, keys that appeared or vanished, new warnings."""
        return await call("read", lambda db, me: queries.get_diff(db, which(db, project), run, suite, machine))

    @server.tool()
    async def get_failures(run: str, suite: str | None = None, machine: str | None = None,
                           project: str | None = None) -> Answer:
        """What failed in a run: suites that did not pass (fail, timeout, crash, setup), every
        failing check with its detail, and every unexpected error the kit caught."""
        return await call("read", lambda db, me: queries.get_failures(db, which(db, project), run, suite, machine))

    @server.tool()
    async def get_log(run: str, suite: str, tail: int = 200, machine: str | None = None,
                      project: str | None = None) -> Answer:
        """The last `tail` lines (at most 2000) of a suite's console log in a run - for a crash or
        timeout that left no checks behind, or a script error's backtrace."""
        return await call("read", lambda db, me: queries.get_log(
            db, which(db, project), run, suite, machine, max(1, min(tail, 2000))))

    @server.tool()
    async def get_work(item: int | None = None, include_ended: bool = False,
                       project: str | None = None) -> Answer:
        """Work items. Without `item`: the open ones (with `include_ended`, cleared and closed too).
        With `item`: what it is, every run it was seen in, and its log with its notes - where
        work on it starts."""
        def ask(db: sqlite3.Connection, me: str) -> dict:
            work.expire_leases(db)
            if item is not None:
                return work.show(db, item, work.blind(db, me))
            return {"items": work.items(db, project=which(db, project),
                                        statuses=None if include_ended else work.LIVE, blind=work.blind(db, me))}
        return await call("read", ask)

    @server.tool()
    async def add_note(text: str, item: int | None = None, run: str | None = None,
                       key: str | None = None, machine: str | None = None,
                       project: str | None = None) -> Answer:
        """A short note, signed with your token's name, on exactly one of: a work item, a run, a
        check or measurement key. Notes are shared context for whoever comes next - say what you
        found and how you know it, not what others must do."""
        bound_to(item)
        def ask(db: sqlite3.Connection, me: str) -> dict:
            name = which(db, project)
            run_id = queries.find_run(db, name, run, machine)["id"] if run is not None else None
            return notes.add(db, name, me, text, item=item, run_id=run_id, key=key)
        return await call("note", ask)

    @server.tool()
    async def claim(item: int, minutes: int = 30) -> Answer:
        """Lease an open work item to yourself, so no one else starts it. Renew with heartbeat
        before it expires; release it when you stop."""
        bound_to(item)
        return await call("work", lambda db, me: {"item": item, "holder": me,
                                                  "expires": work.claim(db, item, me, max(1, min(minutes, 240)))})

    @server.tool()
    async def heartbeat(item: int, minutes: int = 30) -> Answer:
        """Extend your own lease on an item."""
        bound_to(item)
        return await call("work", lambda db, me: {"item": item, "holder": me,
                                                  "expires": work.renew(db, item, me, max(1, min(minutes, 240)))})

    @server.tool()
    async def release(item: int, reason: str = "") -> Answer:
        """Give your lease on an item back."""
        bound_to(item)
        def ask(db: sqlite3.Connection, me: str) -> dict:
            work.release(db, item, me, reason)
            return {"item": item, "released": True}
        return await call("work", ask)

    @server.tool()
    async def cross_check(item: int, reason: str = "") -> Answer:
        """Ask for an independent, blind check of a triaged item by another model. The fleet
        starts it within its limits; the two results are then compared field by field and the
        item becomes 'agreed' or 'disputed'. Say why in `reason`."""
        bound_to(item)
        return await call("run", lambda db, me: {"item": item, "check": work.want_check(db, item, me, reason)})

    @server.tool()
    async def get_skill(name: str, project: str | None = None) -> Answer:
        """A skill: its procedure, the tools it uses, this project's notes on it, the background
        guide, and the JSON schema its result must match. Read it before you start the work."""
        return await call("read", lambda db, me: skills.load(settings, which(db, project), name))

    @server.tool()
    async def give_verdict(item: int, like: int | None = None, classification: str | None = None,
                           recommendation: str | None = None, commit: str | None = None,
                           note: str = "") -> Answer:
        """The developer's verdict on a work item: what it really was. Either `like` - the id of
        the result that was right - or a classification and a recommendation (and the first bad
        commit, if known). Every result on the item is scored against it. A later verdict
        replaces this one."""
        return await call("verdict", lambda db, me: verdicts.give(
            db, settings, item, me, "mcp", like=like, classification=classification,
            recommendation=recommendation, commit=commit, note=note))

    @server.tool()
    async def get_stats(since: str = "30d", project: str | None = None) -> Answer:
        """How each model does: per model and harness - results as first pass and as check,
        rejected submissions, failed leases, agreement with the other pass, accuracy against the
        developer's verdicts per field, mean cost and duration; the same per skill version; and
        each pair of models that checked each other, with how often both were wrong together."""
        return await call("read", lambda db, me: stats.compute(db, which(db, project), queries.since_time(since)))

    @server.tool()
    async def submit_result(item: int, skill: str, result: dict[str, Any], model: str | None = None,
                            harness: str | None = None) -> Answer:
        """Your result for a work item you hold the lease on, matching the skill's schema. Name
        the model and harness you are. A result that does not fit is rejected with every reason -
        correct it and submit again. An accepted triage moves the item to 'triaged' and ends your lease; a fix pass submits skill "fix", and its worktree is then gated."""
        bound_to(item)
        def ask(db: sqlite3.Connection, me: str) -> dict:
            row = db.execute("SELECT project FROM items WHERE id = ?", (item,)).fetchone()
            if row is None:
                raise Refused(f"no item #{item}")
            loaded = skills.load(settings, row["project"], skill)
            found = skills.problems(db, row["project"], loaded, result,
                                    lambda ref: runs.commit_exists(settings, row["project"], ref))
            lease = db.execute("SELECT id, model, harness, auth, pass FROM leases WHERE token_name = ?", (me,)).fetchone()
            own = {"fix": fixes.SKILL, "review": reviews.SKILL}.get(lease["pass"], "triage") if lease is not None else None
            if lease is not None and lease["pass"] != "trial" and skill != own:
                raise Refused(f"this lease is a {lease['pass']} pass - it submits {own}, not {skill}")
            who = ((lease["model"], f"{lease['harness']} ({lease['auth']})") if lease is not None
                   else (model, harness))      # the coordinator knows what it started - self-reports aside
            if found:                          # kept apart: this transaction is rolled back with the refusal
                with store.connect(settings.database) as kept:
                    kept.execute("""INSERT INTO rejections (item_id, skill, skill_version, author, model, harness,
                                    reasons, created) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                                 (item, skill, loaded["version"], me, *who, json.dumps(found), store.now()))
                raise Refused("the result does not fit - " + "; ".join(found))
            if skill == fixes.SKILL:
                return fixes.submit(db, item, me, loaded["version"], result)
            if skill == reviews.SKILL:
                return reviews.submit(db, item, me, loaded["version"], result)
            return work.submit(db, item, me, skill, loaded["version"], result, *who)
        return await call("work", ask)

    @server.tool()
    async def get_commit(ref: str, path: str | None = None, project: str | None = None) -> Answer:
        """A commit of the project as the coordinator's checkout of GitHub has it: its message,
        parents and author date, and every file it changed with lines added and removed. With
        `path`, that file's diff in the commit (at most 400 lines). Use it to say what a first
        bad commit changed - and cite it as evidence of kind commit."""
        return await call("read", lambda db, me: runs.commit(settings, which(db, project), ref, path))

    @server.tool()
    async def propose_lesson(text: str, target: str, half: str, skill: str | None = None,
                             item: int | None = None, run: str | None = None, machine: str | None = None,
                             model: str | None = None, harness: str | None = None,
                             project: str | None = None, edits: list[dict[str, str]] | None = None) -> Answer:
        """Propose a change to the agents' guide or a skill - something you learned that the next
        agent should know. `target`: guide, or skill (then name it in `skill`). `half`: generic
        (true of devulTest for any project) or project (true of this project only). It is filed
        as a GitHub issue for the developer to accept or reject; it changes nothing by itself.
        Say what to change and why, and name the item or run that showed it. A few a day at most.
        `edits` (optional): the change itself, as up to 5 replacements `{"old": …, "new": …}` in
        the one file the lesson is about - the generic guide or a skill's SKILL.md, or the
        project's guide or a skill's project.md - each old text copied exactly and found exactly
        once; `old` empty, alone, creates a project.md a skill lacks. A skill's frontmatter is not
        a lesson's to change. With edits, a draft PR is opened for the developer to merge."""
        def ask(db: sqlite3.Connection, me: str) -> dict:
            name = which(db, project)
            run_id = queries.find_run(db, name, run, machine)["id"] if run is not None else None
            return {"lesson": lessons.propose(db, settings, name, me, text, target, half, skill, item,
                                              run_id, model, harness, edits)}
        proposed = await call("note", ask)
        return await run_in_threadpool(lessons.file, settings, proposed["lesson"])

    for skill_name in skills.names():
        def prompt_for(name: str) -> None:
            @server.prompt(name=name, description=f"Start the {name} skill - its procedure, this project's "
                                                  "notes and the result it must give. Name a work item to "
                                                  "start on it.")
            async def prompt(item: str = "") -> str:
                number = int(item) if item.strip().isdigit() else None
                return (await call("read", lambda db, me: {"text": skills.render(
                    skills.load(settings, which(db, None), name), number)}))["text"]
        prompt_for(skill_name)

    @server.resource("devultest://skills/{name}", mime_type="text/markdown",
                     description="A skill, whole, as text.")
    async def skill_text(name: str) -> str:
        return (await call("read", lambda db, me: {"text": skills.render(
            skills.load(settings, which(db, None), name))}))["text"]

    @server.tool()
    async def start_run(ref: str = "", suites: list[str] | None = None, params: list[str] | None = None,
                        project: str | None = None) -> Answer:
        """Run suites on the coordinator's machine at a branch, tag or commit that exists on
        GitHub - never uncommitted code. No `ref` runs the default branch. Returns a request id at
        once; ask run_status for it. No `suites` runs the project's default set; `params` are
        NAME=VALUE (e.g. "seed=77"), given to every suite. One run at a time; a few may wait."""
        return await call("run", lambda db, me: runs.request(
            db, settings, which(db, project), ref, suites or [], params or [], me))

    @server.tool()
    async def run_status(request: int, wait: int = 0) -> Answer:
        """A start_run or test_patch request: queued (with how many are ahead), running, done (with
        the run's id - read it with get_run and get_diff), failed, refused or interrupted (with the
        reason and the end of its log). `wait` (up to 120 seconds) holds the answer until the
        request is no longer queued or running."""
        deadline = time.monotonic() + min(max(wait, 0), 120)
        while True:
            out = await call("read", lambda db, me: runs.status(db, settings, request))
            if out.get("status") not in ("queued", "running") or time.monotonic() >= deadline:
                return out
            await asyncio.sleep(2)

    @server.tool()
    async def test_patch(suites: list[str] | None = None, params: list[str] | None = None,
                         over: str = "fix") -> Answer:
        """For an agent whose work edits: your worktree's changes, taken now as a patch, run over
        your item's commit in the sandbox - the same suites and params as start_run. Returns the
        request id, the patch's hash and what it changes; ask run_status (with `wait`). Refused, with
        the reason, for a link, a protected path (baselines, .github, the kit, devultest.toml), a path
        outside your scope, or past 200 files and 1 MB. Your prompt says how many a lease. A reviewer:
        `over` "fix" runs your probe with the fix, "commit" without it."""
        return await call("run", lambda db, me: patch.test(db, settings, agents.lease_root(settings), me,
                                                            suites or [], params or [], over))

    @server.tool()
    async def get_fix(fix: int) -> Answer:
        """A fix pass on a work item: its diff against its commit, the gate's report, the writer's
        result (files and reasons, risks, what it could not change) and the item's triage."""
        def ask(db: sqlite3.Connection, me: str) -> dict:
            row = db.execute("SELECT item_id FROM fixes WHERE id = ?", (fix,)).fetchone()
            if row is None:
                raise Refused(f"no fix #{fix}")
            bound_to(row["item_id"])
            return reviews.fix_view(db, settings, fix)
        return await call("read", ask)
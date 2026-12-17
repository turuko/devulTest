"""The devultest command."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import os
import json

from . import __version__, baseline, config, diff, launch, listing, push, readout, remote, report, run, sync
from .errors import EXIT_CLEAN, EXIT_FAIL, EXIT_MOVED, EXIT_SETUP, Refused, SetupError


class _Parser(argparse.ArgumentParser):
    """argparse exits with 2 on a bad command line; here 2 means measurements moved, so a bad
    command line is a broken setup instead."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: {message}", file=sys.stderr)
        sys.exit(EXIT_SETUP)


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(prog="devultest",
                     description="Structured test results, baselines and agents for Godot projects.")
    parser.add_argument("--version", action="version", version=f"devultest {__version__}")
    commands = parser.add_subparsers(dest="command", required=True, metavar="command")

    p = commands.add_parser("check", help="read both config files and say what they hold")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_check)

    p = commands.add_parser("sync", help="copy the kit's addon into the project")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.add_argument("--force", action="store_true", help="overwrite changes made in the project's copy")
    p.set_defaults(handler=_sync)

    p = commands.add_parser("import", help="import the project's resources, as the editor would")
    p.add_argument("--timeout", type=float, default=600.0, help="seconds before giving up (600)")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_import)

    p = commands.add_parser("run", help="run suites and judge each one")
    p.add_argument("suites", nargs="*", help="suites by name")
    p.add_argument("--tag", action="append", default=[], help="every suite with this tag (repeatable)")
    p.add_argument("--set", dest="set_name", help="a set from devultest.toml")
    p.add_argument("--param", action="append", default=[], metavar="NAME=VALUE",
                   help="a suite parameter, given to every suite chosen (repeatable)")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.add_argument("--strict", action=argparse.BooleanOptionalAction, default=None,
                   help="exit 2 when anything changed against the baseline "
                        "(default: on, except under CI)")    
    p.set_defaults(handler=_run)

    p = commands.add_parser("list", help="ask Godot which suites the project has, and show them")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_list)

    p = commands.add_parser("diff", help="a run against its baseline, or against another run")
    p.add_argument("run", nargs="?", help="a run id (default: the latest)")
    p.add_argument("--against", help="another run's id, instead of the baseline")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.add_argument("--from", dest="from_folder", type=Path,
                   help="a run folder from elsewhere - a CI run's results, downloaded")
    p.set_defaults(handler=_diff)

    p = commands.add_parser("accept", help="make a run's results this machine's baseline")
    p.add_argument("run", nargs="?", help="a run id (default: the latest)")
    p.add_argument("--suite", action="append", default=[], help="only this suite (repeatable)")
    p.add_argument("--allow-failures", action="store_true",
                   help="accept a suite that failed - its failures become the baseline")
    p.add_argument("--yes", action="store_true", help="do not ask first")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.add_argument("--from", dest="from_folder", type=Path,
                   help="a run folder from elsewhere - a CI run's results, downloaded")
    p.set_defaults(handler=_accept)

    p = commands.add_parser("report", help="show a run's report")
    p.add_argument("run", nargs="?", help="a run id (default: the latest)")
    p.add_argument("--format", choices=["text", "md", "junit"], default="text")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_report)

    p = commands.add_parser("serve", help="run the coordinator (needs devultest[coordinator])")
    p.add_argument("--config", type=Path,
                   help="the coordinator's config (default /etc/devultest/coordinator.toml)")
    p.set_defaults(handler=_serve)
    
    
    p = commands.add_parser("model-proxy", help="the key-injecting model proxy agents reach the model through")
    p.add_argument("--port", type=int, default=8890)
    p.add_argument("--upstream", default="https://api.anthropic.com", help="the provider's API")
    p.add_argument("--coordinator", default="http://127.0.0.1:8765", help="asked whether a token is a live lease")
    p.add_argument("--api-key-file", type=Path, help="the API key - readable by this service's user alone")
    p.add_argument("--oauth-token-file", type=Path, help="the subscription token, when it is injected too")
    p.add_argument("--openai-key-file", type=Path, help="an OpenAI API key - with it, /openai/ is served (211)")
    p.add_argument("--openai-upstream", default="https://api.openai.com", help="OpenAI's API")
    p.set_defaults(handler=_model_proxy)

    p = commands.add_parser("push", help="send a run to the coordinator")
    p.add_argument("run", nargs="?", help="a run id (default: the latest)")
    p.add_argument("--from", dest="from_folder", type=Path, help="a run folder from elsewhere")
    p.add_argument("--to", help=f"the coordinator's URL (default: ${remote.URL_ENV})")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_push)

    p = commands.add_parser("situation", help="what the coordinator knows now - failing, "
                                              "awaiting acceptance, unstable")
    p.add_argument("--since", default="24h",
                   help="what counts as recent: 90m, 24h, 7d or an ISO time (24h)")
    p.add_argument("--to", help=f"the coordinator's URL (default: ${remote.URL_ENV})")
    p.add_argument("--json", action="store_true", help="the coordinator's answer, as it came")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_situation)

    p = commands.add_parser("history", help="a measurement or a check across the pushed runs")
    p.add_argument("key")
    p.add_argument("--param", action="append", default=[], metavar="NAME=VALUE",
                   help="one parameter set of a measurement (repeatable)")
    p.add_argument("--machine", help="only this machine's runs")
    p.add_argument("--branch", help="only this branch's runs")
    p.add_argument("--source", choices=["ci", "local", "agent"],
                   help="only CI's runs, local ones, or those the coordinator ran for an agent")
    p.add_argument("--dirty", action="store_true", help="include runs made from uncommitted changes")
    p.add_argument("--limit", type=int, default=50, help="how many of the newest runs (50)")
    p.add_argument("--to", help=f"the coordinator's URL (default: ${remote.URL_ENV})")
    p.add_argument("--json", action="store_true", help="the coordinator's answer, as it came")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_history)

    p = commands.add_parser("fleet", help="administer the coordinator, on its own machine")
    p.add_argument("--config", type=Path,
                   help="the coordinator's config (default /etc/devultest/coordinator.toml)")
    fleet = p.add_subparsers(dest="fleet_command", required=True, metavar="command")
    q = fleet.add_parser("token-add", help="make a token - shown once")
    q.add_argument("name")
    q.add_argument("--scope", action="append", required=True, choices=["push", "read", "note", "work", "run", "verdict"])
    fleet.add_parser("tokens", help="list the tokens")
    q = fleet.add_parser("token-revoke", help="revoke a token")
    q.add_argument("name")
    q = fleet.add_parser("runs", help="the latest runs in")
    q.add_argument("--limit", type=int, default=20)
    q = fleet.add_parser("agents", help="the fleet: its state, its profiles, the latest leases")
    q.add_argument("--limit", type=int, default=20)
    fleet.add_parser("drain", help="start no new agents; running ones finish")
    q = fleet.add_parser("resume", help="start agents again - or, with a profile, end its fallback")
    q.add_argument("profile", nargs="?")
    fleet.add_parser("stop", help="stop every running agent now")
    q = fleet.add_parser("launch", help="start an agent for an item by hand")
    q.add_argument("item", type=int)
    q.add_argument("--profile", required=True)
    q = fleet.add_parser("lessons", help="lessons agents proposed, and their GitHub issues")
    q.add_argument("--all", action="store_true", help="accepted and rejected ones too")
    q.add_argument("--refresh", action="store_true", help="read each issue's state back from GitHub first")
    q.add_argument("--file", action="store_true", help="file pending lessons now")
    fleet.add_parser("issues", help="bring every work item's GitHub issue up to date now")
    q = fleet.add_parser("stats", help="how each model does: results, agreement, verdicts, cost")
    q.add_argument("--since", default="30d", help="90m, 24h, 7d or an ISO time (30d)")
    q.add_argument("--project")
    q = fleet.add_parser("queue", help="the latest start_run requests")
    q.add_argument("--limit", type=int, default=20)
    q = fleet.add_parser("work", help="work items: list, show, claim, release, close, reopen, check, verdict, issue, baseline, fix, fixpr")
    items = q.add_subparsers(dest="work_command", required=True, metavar="command")
    w = items.add_parser("list", help="open items")
    w.add_argument("--all", action="store_true", help="every item, cleared and closed too")
    w = items.add_parser("show", help="one item: what it is, its runs and its log")
    w.add_argument("id", type=int)
    w = items.add_parser("claim", help="lease an open item")
    w.add_argument("id", type=int)
    w.add_argument("--as", dest="holder", required=True, help="who holds the lease")
    w.add_argument("--minutes", type=int, default=30, help="how long it lasts (30)")
    w = items.add_parser("release", help="give a lease back")
    w.add_argument("id", type=int)
    w.add_argument("--as", dest="holder", required=True, help="who holds the lease")
    w.add_argument("--reason", default="")
    w = items.add_parser("close", help="close an item by hand - it stays closed")
    w.add_argument("id", type=int)
    w.add_argument("--reason", default="")
    w = items.add_parser("reopen", help="reopen a cleared or closed item")
    w.add_argument("id", type=int)
    w = items.add_parser("check", help="ask for a blind check of a triaged item by another model")
    w.add_argument("id", type=int)
    w.add_argument("--reason", default="")
    w = items.add_parser("issue", help="give an item raised before issues existed a GitHub issue")
    w.add_argument("id", type=int)
    w = items.add_parser("verdict", help="what the item really was - every result on it is scored against it")
    w.add_argument("id", type=int)
    w.add_argument("--like", type=int, help="the id of the result that was right")
    w.add_argument("--classification")
    w.add_argument("--recommendation")
    w.add_argument("--commit", help="the first bad commit, if known")
    w.add_argument("--note", default="")
    q = fleet.add_parser("sandbox-check", help="prove a unit against a hostile stand-in with a full shell")
    q.add_argument("--harness", default="claude-code", help="whose environment an agent's check runs with (claude-code)")
    q.add_argument("--unit", choices=("agent", "run"), default="agent",
                   help="the agent's unit (devultest-agent@) or the run's (devultest-run@)")
    q.add_argument("--trial", action="store_true",
                   help="the edit trial instead: a real agent of --profile edits, tries a protected file and tests its patch")
    q.add_argument("--profile", default="sonnet-api", help="the trial's profile (sonnet-api)")
    q.add_argument("--item", type=int, help="the work item whose commit the trial works on (the newest)")
    q.add_argument("--suite", action="append", default=[], help="a suite the trial's patched run runs (all if none)")
    w = items.add_parser("baseline", help="open the baseline PR an accept_baseline verdict wants, now")
    w.add_argument("id", type=int)
    w = items.add_parser("fix", help="ask for a fix pass on an item - as /fix on its issue")
    w.add_argument("id", type=int)
    w.add_argument("--profile", help="the writer, in place of the one its record would choose")
    w = items.add_parser("fixpr", help="open the PR for an item's newest passed fix, now")
    w.add_argument("id", type=int)
    q = fleet.add_parser("fixes", help="each writer's record, and the latest fix passes")
    q.add_argument("--limit", type=int, default=20)
    p.set_defaults(handler=_fleet)

    p = commands.add_parser("host", help="the coordinator's machine, as root: check, install, upgrade (207)")
    p.add_argument("--config", type=Path,
                   help="the coordinator's config (default /etc/devultest/coordinator.toml)")
    hosts = p.add_subparsers(dest="host_command", required=True, metavar="command")
    hosts.add_parser("check", help="how this machine differs from what this release expects - changes nothing")
    q = hosts.add_parser("install", help="make the machine as this release expects, after showing what changes")
    q.add_argument("--yes", action="store_true", help="without asking")
    for name, text in (("upgrade", "to a release: fetch its tag, build it beside this one, switch to it"),
                       ("switch", "to the version this command is, from the one running - upgrade's last step")):
        q = hosts.add_parser(name, help=text)
        if name == "upgrade":
            q.add_argument("tag", help="vX.Y.Z")
        else:
            q.add_argument("--to", required=True, help="X.Y.Z - this command's own version")
        q.add_argument("--wait", type=int, default=15, help="minutes to wait for running leases and runs (15)")
        q.add_argument("--stop", action="store_true", help="stop running agents rather than wait for them")
        q.add_argument("--yes", action="store_true", help="without asking")
    q = hosts.add_parser("agent", help="add an agent: a profile of its own, proven before it works (208, 220)")
    agent = q.add_subparsers(dest="agent_command", required=True, metavar="command")
    q = agent.add_parser("add", help="install its harness, ask for its key and model, check it, then enable it")
    q.add_argument("name", help="the profile's name, e.g. codex-api")
    q.add_argument("--harness", required=True, help="codex or claude-code")
    q.add_argument("--auth", default="api-key", help="api-key (the default)")
    q.add_argument("--budget", type=float, default=1.0, help="USD a lease (1.0)")
    q.add_argument("--minutes", type=int, default=20, help="minutes a lease (20)")
    q.add_argument("--wait", type=int, default=15, help="minutes to wait for running leases and runs (15)")
    q.add_argument("--yes", action="store_true", help="without asking")
    p.set_defaults(handler=_host)

    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except SetupError as e:
        print(f"devultest: {e}", file=sys.stderr)
        return EXIT_SETUP
    except Refused as e:
        print(f"devultest: {e}", file=sys.stderr)
        return EXIT_FAIL
    

def _run(args) -> int:
    project = config.load_project(config.find_project(args.project))
    machine = config.load_machine(project)
    for p in args.param:
        if "=" not in p:
            raise SetupError(f"--param '{p}' is not NAME=VALUE")
    listed = listing.list_suites(project, machine)
    suites = run.select(project, listed, args.suites, args.tag, args.set_name)
    strict = args.strict if args.strict is not None else not os.environ.get("CI")
    return run.execute(project, machine, suites,
                       {"suites": args.suites, "tags": args.tag, "set": args.set_name,
                        "params": args.param}, strict, args.param)


def _list(args) -> int:
    project = config.load_project(config.find_project(args.project))
    machine = config.load_machine(project)
    listed = listing.list_suites(project, machine, fresh=True)
    for s in listed.values():
        if s.problem:
            print(f"  {s.name:<12} CANNOT RUN  {s.problem}")
        else:
            print(f"  {s.name:<12} {','.join(s.tags) or '-':<14} {s.timeout:>5g} s  "
                  f"{s.fixture or '-':<10} {s.path}")
    return EXIT_SETUP if any(s.problem for s in listed.values()) else EXIT_CLEAN


def _diff(args) -> int:
    project = config.load_project(config.find_project(args.project))
    if args.from_folder is not None:
        _, folder, manifest = run.read_run_folder(args.from_folder)
    else:
        _, folder, manifest = run.find_run(project, args.run)
    against = None
    if args.against:
        other_id, other_folder, _ = run.find_run(project, args.against)
        against = (other_id, other_folder)
    diffs = run.compare_run(project, folder, manifest, against)
    print(f"run {manifest['run']} ({manifest['machine']}):")
    print("\n".join(report.diff_block(diffs)))
    return EXIT_MOVED if any(d.differs for d in diffs.values()) else EXIT_CLEAN


def _accept(args) -> int:
    project = config.load_project(config.find_project(args.project))
    if args.from_folder is not None:
        if args.run:
            raise SetupError("give a run id or --from, not both")
        run_id, folder, manifest = run.read_run_folder(args.from_folder)
        target = manifest.get("machine")
        if manifest.get("project") != project.name:
            raise Refused(f"run {run_id} is of '{manifest.get('project')}', not '{project.name}'")
        if target not in project.machines:
            raise Refused(f"run {run_id} was made on '{target}', which {config.PROJECT_FILE} "
                          "does not list")
    else:
        machine = config.load_machine(project)
        run_id, folder, manifest = run.find_run(project, args.run)
        target = machine.name
        if manifest.get("machine") != target:
            raise Refused(f"run {run_id} was made on '{manifest.get('machine')}', this machine is "
                          f"'{target}' - accept another machine's run with --from")
    names = args.suite or list(manifest["suites"])
    plans = []
    for name in names:
        entry = manifest["suites"].get(name)
        if entry is None:
            raise SetupError(f"run {run_id} has no suite '{name}'")
        if entry["status"] in ("setup", "timeout", "crash"):
            raise Refused(f"'{name}' ended in {entry['status']} in run {run_id} - "
                          "its results cannot be a baseline")
        if entry["status"] == "fail" and not args.allow_failures:
            raise Refused(f"'{name}' failed in run {run_id} - fix it, or accept it with "
                          "--allow-failures")
        results = run.records.read(folder / f"{name}.jsonl")
        if results is None:
            raise Refused(f"run {run_id} has no {name}.jsonl - its results cannot be a baseline")
        path = baseline.path_for(project, target, name)
        snap = baseline.snapshot(results)
        d = diff.compare(name, snap, baseline.load(path), project.tolerances, "the baseline")
        plans.append((name, results, snap, path, d))

    for _, _, _, _, d in plans:
        print("\n".join(report.diff_lines(d)))
    if manifest["git"].get("dirty"):
        print(f"note: run {run_id} was made from a tree with uncommitted changes")
    to_write = [p for p in plans if p[4].against is None or p[4].differs]
    if not to_write:
        print("every baseline already matches this run - nothing to write")
        return EXIT_CLEAN
    if not args.yes:
        if not sys.stdin.isatty():
            raise Refused("accept asks before writing - run it in a terminal, or pass --yes")
        answer = input(f"write {len(to_write)} baseline(s) for {target}? [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("nothing written")
            return EXIT_FAIL
    for name, results, snap, path, _ in to_write:
        baseline.write(path, snap, suite=name, machine=target, run_id=run_id,
                       git=manifest["git"], header=results.header or {})
        print(f"wrote {path.relative_to(project.root)}")
    return EXIT_CLEAN


def _report(args) -> int:
    project = config.load_project(config.find_project(args.project))
    _, folder, _ = run.find_run(project, args.run)
    name = {"text": "report.txt", "md": "report.md", "junit": "junit.xml"}[args.format]
    path = folder / name
    if not path.is_file():
        raise SetupError(f"{path} does not exist - the run may predate reports")
    print(path.read_text(encoding="utf-8"), end="")
    return EXIT_CLEAN


def _serve(args) -> int:
    from .coordinator import settings
    try:
        from .coordinator import server
    except ImportError as e:
        raise SetupError("the coordinator needs its extra: pip install 'devultest[coordinator]' "
                         f"({e.name} is not installed)") from e
    server.serve(settings.load(args.config or settings.DEFAULT_PATH))
    return EXIT_CLEAN


def _model_proxy(args) -> int:
    from .coordinator import model_proxy
    if args.api_key_file is None and args.oauth_token_file is None:
        raise SetupError("give the proxy a credential: --api-key-file and/or --oauth-token-file")
    model_proxy.Proxy(args.port, args.upstream, args.coordinator, args.api_key_file, args.oauth_token_file,
                      args.openai_key_file, args.openai_upstream).serve()
    return EXIT_CLEAN


def _push(args) -> int:
    if args.from_folder is not None:
        _, folder, _ = run.read_run_folder(args.from_folder)
    else:
        project = config.load_project(config.find_project(args.project))
        _, folder, _ = run.find_run(project, args.run)
    result = push.push(folder, args.to)
    print(f"{result['status']}: run {result['run']} of {result['project']} on {result['machine']}")
    for action, item in result.get("work", []):
        print(f"  item #{item}: {action}")
    return EXIT_CLEAN


def _situation(args) -> int:
    project = config.load_project(config.find_project(args.project))
    answer = remote.call("/api/situation", url=args.to,
                         query=[("project", project.name), ("since", args.since)])
    print(json.dumps(answer, indent=2) if args.json else readout.situation(answer))
    return EXIT_CLEAN


def _history(args) -> int:
    project = config.load_project(config.find_project(args.project))
    query = [("project", project.name), ("key", args.key), ("limit", str(args.limit))]
    query += [("param", p) for p in args.param]
    query += [(name, getattr(args, name)) for name in ("machine", "branch", "source")
              if getattr(args, name)]
    if args.dirty:
        query.append(("dirty", "1"))
    answer = remote.call("/api/history", url=args.to, query=query)
    print(json.dumps(answer, indent=2) if args.json else readout.history(answer))
    return EXIT_FAIL if answer["kind"] == "none" else EXIT_CLEAN


def _fleet(args) -> int:
    from .coordinator import admin, settings
    return admin.main(args, settings.load(args.config or settings.DEFAULT_PATH))


def _host(args) -> int:
    from . import host
    return host.main(args)


def _check(args) -> int:
    project = config.load_project(config.find_project(args.project))
    machine = config.load_machine(project)
    found = machine.godot.is_file()
    print(f"project    {project.name}, at {project.root}")
    print(f"machine    {machine.name} ({project.machines[machine.name].platform}), "
          f"{machine.jobs} at a time - {machine.path}")
    print(f"godot      {project.godot} wanted; {machine.godot}{'' if found else '  - NOT FOUND'}")
    print(f"results    {project.results}")
    print(f"baselines  {project.baselines / machine.name}")
    print(f"suites     {project.root / project.suites_path}  (devultest list shows them)")
    for key, scene in project.fixtures.items():
        print(f"fixture    {key:<10} {scene}")
    print(f"adapter    {project.adapter or '-'}")
    for st in project.sets.values():
        print(f"set        {st.name:<10} tags {','.join(st.tags) or '-'}  suites {','.join(st.suites) or '-'}")
    kit = project.root / "addons" / sync.ADDON
    if kit.is_dir():
        have = sync.addon_version(kit)
        note = "" if sync.same_line(have, __version__) else f" - this devultest is {__version__}: run devultest sync"
        print(f"kit        {have} in the project{note}")
    else:
        print("kit        not in the project - run devultest sync")
    return EXIT_CLEAN if found else EXIT_SETUP


def _sync(args) -> int:
    root = config.find_project(args.project)
    config.load_project(root)            # only write into a project devultest can read
    result = sync.sync(root, force=args.force)
    was = f"replacing {result.old_version}" if result.old_version else "the first sync"
    print(f"synced the kit {result.new_version} into {result.target} ({was})")
    for label, files in (("added", result.added), ("changed", result.changed),
                         ("removed", result.removed)):
        for f in files:
            print(f"  {label:<8} {f}")
    print("open the project in the editor once (or run Godot with --import) to register its classes")
    return EXIT_CLEAN


def _import(args) -> int:
    project = config.load_project(config.find_project(args.project))
    machine = config.load_machine(project)
    if not machine.godot.is_file():
        raise SetupError(f"no Godot at {machine.godot} (from {machine.path})")
    log = project.root / ".devultest" / "import.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    done = launch.launch(launch.import_command(machine.godot, project.root), args.timeout, log)
    if done.timed_out or done.exit_code != 0:
        raise SetupError(f"the import failed (exit {done.exit_code}"
                         f"{', timed out' if done.timed_out else ''}) - see {log}")
    problems = launch.import_problems(project.root,
                                      log.read_text(encoding="utf-8", errors="replace"))
    if problems:
        shown = "".join(f"\n    {p}" for p in problems[:8])
        more = f"\n    … and {len(problems) - 8} more" if len(problems) > 8 else ""
        raise SetupError(f"the import is incomplete - see {log}{shown}{more}")
    print(f"imported {project.name} in {report.duration(done.duration)}")
    return EXIT_CLEAN


if __name__ == "__main__":
    sys.exit(main())
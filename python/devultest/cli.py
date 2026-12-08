"""The devultest command."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import __version__, config, sync
from .errors import Refused, SetupError
from . import __version__, config, run, sync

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

    p = commands.add_parser("run", help="run suites and judge each one")
    p.add_argument("suites", nargs="*", help="suites by name")
    p.add_argument("--tag", action="append", default=[], help="every suite with this tag (repeatable)")
    p.add_argument("--set", dest="set_name", help="a set from devultest.toml")
    p.add_argument("--project", type=Path, help="the project's folder (default: found upwards)")
    p.set_defaults(handler=_run)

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
    suites = run.select(project, args.suites, args.tag, args.set_name)
    return run.execute(project, machine, suites,
                       {"suites": args.suites, "tags": args.tag, "set": args.set_name})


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
    for s in project.suites.values():
        print(f"suite      {s.name:<10} {' '.join(s.args):<14} {','.join(s.tags) or '-':<12} "
              f"{s.timeout:g} s")
    for st in project.sets.values():
        print(f"set        {st.name:<10} tags {','.join(st.tags) or '-'}  suites {','.join(st.suites) or '-'}")
    kit = project.root / "addons" / sync.ADDON
    if kit.is_dir():
        have = sync.addon_version(kit)
        note = "" if have == __version__ else f" - this devultest is {__version__}: run devultest sync"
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


if __name__ == "__main__":
    sys.exit(main())
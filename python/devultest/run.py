"""devultest run: chooses suites, runs them - longest first, up to the machine's jobs at a time -
judges each, and writes the run's manifest."""
from __future__ import annotations

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from . import __version__, judge, launch, records, sync
from .config import MachineFile, Project, Suite
from .errors import EXIT_CLEAN, EXIT_FAIL, EXIT_SETUP, SetupError

MANIFEST_FORMAT = 1


def select(project: Project, names: list[str], tags: list[str], set_name: str | None) -> list[Suite]:
    chosen: set[str] = set()

    def take(by_name: tuple[str, ...] | list[str], by_tag: tuple[str, ...] | list[str]) -> None:
        for n in by_name:
            if n == "*":
                chosen.update(project.suites)
            elif n in project.suites:
                chosen.add(n)
            else:
                raise SetupError(f"no suite called '{n}' (suites: {', '.join(project.suites)})")
        for t in by_tag:
            tagged = [s.name for s in project.suites.values() if t in s.tags]
            if not tagged:
                raise SetupError(f"no suite is tagged '{t}'")
            chosen.update(tagged)

    if set_name is not None:
        if set_name not in project.sets:
            raise SetupError(f"no set called '{set_name}' (sets: {', '.join(project.sets) or 'none'})")
        take(project.sets[set_name].suites, project.sets[set_name].tags)
    take(names, tags)
    if set_name is None and not names and not tags:
        if "all" in project.sets:
            take(project.sets["all"].suites, project.sets["all"].tags)
        else:
            chosen.update(project.suites)
    return [s for s in project.suites.values() if s.name in chosen]


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


def git_info(root: Path) -> dict:
    status = _git(root, "status", "--porcelain")
    return {"commit": _git(root, "rev-parse", "HEAD"),
            "short": _git(root, "rev-parse", "--short", "HEAD"),
            "branch": _git(root, "rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": None if status is None else bool(status)}


def _new_run_folder(results: Path, short_commit: str | None) -> tuple[str, Path]:
    base = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{short_commit or 'nogit'}"
    run_id, n = base, 1
    while (results / run_id).exists():
        n += 1
        run_id = f"{base}-{n}"
    folder = results / run_id
    folder.mkdir(parents=True)
    return run_id, folder


def _one(project: Project, godot: Path, suite: Suite, folder: Path) -> dict:
    results_file = folder / f"{suite.name}.jsonl"
    log_file = folder / f"{suite.name}.log"
    done = launch.launch(launch.command_for(godot, project.root, suite, results_file),
                         suite.timeout, log_file)
    results = records.read(results_file)
    verdict = judge.judge(done.exit_code, done.timed_out, results,
                          log_file.read_text(encoding="utf-8", errors="replace"))
    header = results.header if results and results.header else {}
    return {
        "command": done.command,
        "exit": done.exit_code,
        "duration_s": round(done.duration, 2),
        "status": verdict.status,
        "reasons": [{"status": s, "text": t} for s, t in verdict.reasons],
        "checks": len(results.checks) if results else 0,
        "failed": [r.get("label", "") for r in results.failed_checks] if results else [],
        "errors": len(results.unexpected_errors) if results else 0,
        "warnings": len(results.events("warning")) if results else 0,
        "leaks": verdict.leaks,
        "godot": {"version": header.get("godot"), "hash": header.get("godot_hash")},
    }
    
    
def execute(project: Project, machine: MachineFile, suites: list[Suite], asked: dict) -> int:
    if not machine.godot.is_file():
        raise SetupError(f"no Godot at {machine.godot} (from {machine.path})")
    kit = project.root / "addons" / sync.ADDON
    if kit.is_dir() and sync.addon_version(kit) != __version__:
        print(f"warning: the project has kit {sync.addon_version(kit)}, this devultest is "
              f"{__version__} - run devultest sync")

    git = git_info(project.root)
    run_id, folder = _new_run_folder(project.results, git["short"])
    started = datetime.now(timezone.utc)
    clock = time.monotonic()
    order = sorted(suites, key=lambda s: -s.timeout)          # longest first; ties keep TOML order
    print(f"run {run_id}: {len(order)} suite{'s' if len(order) != 1 else ''}, "
          f"{machine.jobs} at a time")

    done: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=machine.jobs) as pool:
        futures = {pool.submit(_one, project, machine.godot, s, folder): s for s in order}
        for future in as_completed(futures):
            suite = futures[future]
            done[suite.name] = future.result()
            _print_suite(suite.name, done[suite.name])

    statuses = {entry["status"] for entry in done.values()}
    code = EXIT_SETUP if "setup" in statuses else EXIT_CLEAN if statuses == {"pass"} else EXIT_FAIL
    manifest = {
        "format": MANIFEST_FORMAT, "run": run_id, "runner": __version__,
        "project": project.name, "machine": machine.name,
        "platform": project.machines[machine.name].platform,
        "godot": {"path": str(machine.godot),
                  **next((e["godot"] for e in done.values() if e["godot"]["version"]), {})},
        "git": git, "asked": asked,
        "started": started.isoformat(timespec="seconds"),
        "ended": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "suites": {s.name: done[s.name] for s in suites},
        "exit": code,
    }
    (folder / "run.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
    (project.results / "latest").write_text(run_id + "\n", encoding="utf-8")
    word = {EXIT_CLEAN: "PASS", EXIT_FAIL: "FAIL", EXIT_SETUP: "SETUP"}[code]
    print(f"run {run_id}: {word} ({len(suites)} suites, {_duration(time.monotonic() - clock)})")
    return code


def _print_suite(name: str, entry: dict) -> None:
    print(f"  {name:<12} {entry['status'].upper():<8} {entry['checks']:>5} checks  "
          f"{_duration(entry['duration_s'])}")
    if entry["status"] != "pass":
        for reason in entry["reasons"]:
            print(f"      {reason['text']}")
        for label in entry["failed"][:5]:
            print(f"      FAIL  {label}")
        if len(entry["failed"]) > 5:
            print(f"      … and {len(entry['failed']) - 5} more")


def _duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} s"
    return f"{int(seconds // 60)} min {int(seconds % 60)} s"
"""devultest run: chooses suites, runs them - longest first, up to the machine's jobs at a time -
judges each, and writes the run's manifest."""
from __future__ import annotations

import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from collections.abc import Sequence

from . import __version__, baseline, diff, judge, launch, records, report, sync
from .config import MachineFile, Project, Suite
from .errors import EXIT_CLEAN, EXIT_FAIL, EXIT_MOVED, EXIT_SETUP, SetupError

MANIFEST_FORMAT = 1


def select(project: Project, listed: dict[str, Suite], names: list[str], tags: list[str],
           set_name: str | None) -> list[Suite]:
    chosen: set[str] = set()

    def take(by_name: tuple[str, ...] | list[str], by_tag: tuple[str, ...] | list[str]) -> None:
        for n in by_name:
            if n == "*":
                chosen.update(listed)
            elif n in listed:
                chosen.add(n)
            else:
                raise SetupError(f"no suite called '{n}' (suites: {', '.join(listed)})")
        for t in by_tag:
            tagged = [s.name for s in listed.values() if t in s.tags]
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
            chosen.update(listed)
    return [s for s in listed.values() if s.name in chosen]


def _git(root: Path, *args: str) -> str | None:
    try:
        out = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout.strip() if out.returncode == 0 else None


GIT_ENV = "DEVULTEST_GIT"         # the commit's facts, for a tree with no .git (the coordinator's runs)


def git_info(root: Path) -> dict:
    given = os.environ.get(GIT_ENV)
    if given:
        facts = json.loads(given)
        return {k: facts.get(k) for k in ("commit", "short", "branch", "dirty")}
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


def read_run_folder(folder: Path) -> tuple[str, Path, dict]:
    """A run's folder from anywhere - a CI run's results, downloaded - with its id and manifest."""
    try:
        manifest = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SetupError(f"no readable run.json in {folder}") from e
    return str(manifest.get("run", folder.name)), folder, manifest


def find_run(project: Project, run_id: str | None) -> tuple[str, Path, dict]:
    """A run by id, or the latest - with its folder and manifest."""
    if run_id is None:
        latest = project.results / "latest"
        if not latest.is_file():
            raise SetupError("no runs yet - devultest run first")
        run_id = latest.read_text(encoding="utf-8").strip()
    folder = project.results / run_id
    if not (folder / "run.json").is_file():
        raise SetupError(f"no readable run '{run_id}' in {project.results}")
    return read_run_folder(folder)


def compare_run(project: Project, folder: Path, manifest: dict,
                against: tuple[str, Path] | None = None) -> dict[str, diff.SuiteDiff]:
    """Every suite that ran to a verdict, against its baseline on the run's machine - or against
    another run's results, when one is given."""
    diffs: dict[str, diff.SuiteDiff] = {}
    for name, entry in manifest["suites"].items():
        if entry["status"] not in ("pass", "fail"):
            continue
        results = records.read(folder / f"{name}.jsonl")
        if results is None:
            continue
        if against is None:
            before = baseline.load(baseline.path_for(project, manifest["machine"], name))
            label = "the baseline"
        else:
            other = records.read(against[1] / f"{name}.jsonl")
            before = baseline.snapshot(other) if other else None
            label = f"run {against[0]}"
        diffs[name] = diff.compare(name, baseline.snapshot(results), before,
                                   project.tolerances, label)
    return diffs


def _one(project: Project, godot: Path, suite: Suite, folder: Path, params: list[str]) -> dict:
    if suite.problem:
        return _unrun(suite.problem)
    results_file = folder / f"{suite.name}.jsonl"
    log_file = folder / f"{suite.name}.log"
    done = launch.launch(launch.command_for(godot, project, suite, results_file, params),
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
    

def _unrun(problem: str) -> dict:
    """A suite the listing found but that cannot run: a broken setup, never launched."""
    return {"command": [], "exit": EXIT_SETUP, "duration_s": 0.0, "status": "setup",
            "reasons": [{"status": "setup", "text": problem}], "checks": 0, "failed": [],
            "errors": 0, "warnings": 0, "leaks": [], "godot": {"version": None, "hash": None}}
    
    
def execute(project: Project, machine: MachineFile, suites: list[Suite], asked: dict,
            strict: bool, params: Sequence[str] = ()) -> int:
    if not machine.godot.is_file():
        raise SetupError(f"no Godot at {machine.godot} (from {machine.path})")
    launch.require_imported(project.root)
    kit = project.root / "addons" / sync.ADDON
    if kit.is_dir() and not sync.same_line(sync.addon_version(kit), __version__):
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
        futures = {pool.submit(_one, project, machine.godot, s, folder, list(params)): s
                   for s in order}
        for future in as_completed(futures):
            suite = futures[future]
            done[suite.name] = future.result()
            print("\n".join(report.suite_lines(suite.name, done[suite.name], limit=5)))

    statuses = {entry["status"] for entry in done.values()}
    code = EXIT_SETUP if "setup" in statuses else EXIT_CLEAN if statuses == {"pass"} else EXIT_FAIL
    manifest = {
        "format": MANIFEST_FORMAT, "run": run_id, "runner": __version__,
        "project": project.name, "machine": machine.name,
        "platform": project.machines[machine.name].platform,
        "godot": {"path": str(machine.godot),
                  **next((e["godot"] for e in done.values() if e["godot"]["version"]), {})},
        "git": git, "asked": asked, "strict": strict,
        "started": started.isoformat(timespec="seconds"),
        "ended": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "suites": {s.name: done[s.name] for s in suites},
    }

    diffs = compare_run(project, folder, manifest)
    if code == EXIT_CLEAN and strict and any(d.changes for d in diffs.values()):
        code = EXIT_MOVED
    manifest["exit"] = code
    manifest["diff"] = {name: {"against": d.against, "changes": d.changes,
                               "newly_failing": len(d.newly_failing), "moved": len(d.moved)}
                        for name, d in diffs.items()}

    (folder / "run.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n",
                                     encoding="utf-8")
    (folder / "report.txt").write_text(report.text(manifest, diffs), encoding="utf-8")
    (folder / "report.md").write_text(report.markdown(manifest, diffs), encoding="utf-8")
    (folder / "junit.xml").write_text(report.junit(manifest, folder), encoding="utf-8")
    (folder / "diff.json").write_text(
        json.dumps({"format": 1, "suites": {n: diff.as_json(d) for n, d in diffs.items()}},
                   indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (project.results / "latest").write_text(run_id + "\n", encoding="utf-8", newline="\n")

    print("\n".join(report.diff_block(diffs, limit=10)))
    print(f"run {run_id}: {report.WORDS[code]} ({len(suites)} suites, "
          f"{report.duration(time.monotonic() - clock)})")
    return code
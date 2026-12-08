"""Decides what happened to one suite - setup, timeout, crash, fail or pass, the first that
applies in that order - and keeps every reason found, not only the deciding one."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .records import SUPPORTED_FORMATS, ResultsFile

ORDER = ("setup", "timeout", "crash", "fail")
LEAK = re.compile(r"leaked at exit|still in use at exit", re.IGNORECASE)


@dataclass
class Verdict:
    status: str = "pass"
    reasons: list[tuple[str, str]] = field(default_factory=list)   # (the status it argues, text)
    leaks: list[str] = field(default_factory=list)

    def add(self, status: str, text: str) -> None:
        self.reasons.append((status, text))

    def argues(self, *statuses: str) -> bool:
        return any(s in statuses for s, _ in self.reasons)


def _n(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def judge(exit_code: int, timed_out: bool, results: ResultsFile | None, log: str) -> Verdict:
    v = Verdict(leaks=[line.strip() for line in log.splitlines() if LEAK.search(line)])

    if exit_code == 3:
        v.add("setup", "Godot exited with 3 - the kit could not write its results")
    if timed_out:
        v.add("timeout", "killed at its timeout")

    if results is None:
        v.add("setup", "no results file - Godot never opened one")
    elif results.header is None:
        v.add("setup", "the results file has no header")
    elif results.header.get("format") not in SUPPORTED_FORMATS:
        v.add("setup", f"results format {results.header.get('format')!r} is not one this runner reads")
    else:
        for problem in results.problems:
            v.add("crash", problem)
        if results.end is None:
            if not timed_out:
                v.add("crash", "no end record - Godot stopped before finishing")
        elif results.end.get("exit") != exit_code:
            v.add("crash", f"the end record says exit {results.end.get('exit')}, "
                           f"the process exited with {exit_code}")
        if results.failed_checks:
            v.add("fail", _n(len(results.failed_checks), "failing check"))
        if results.unexpected_errors:
            v.add("fail", _n(len(results.unexpected_errors), "unexpected error"))
        if results.events("kit_error"):
            v.add("fail", _n(len(results.events("kit_error")), "kit error"))
        for what in results.incomplete:
            v.add("fail", f"{what} did not complete")

    if v.leaks:
        v.add("fail", _n(len(v.leaks), "leak warning") + " in the log")
    if exit_code == 0 and v.argues("fail"):
        v.add("fail", "Godot exited with 0, though its results record failures")
    if exit_code not in (0, 3) and not v.argues("timeout", "crash", "fail"):
        v.add("fail", f"Godot exited with {exit_code}, but its results record no failure")

    v.status = next((s for s in ORDER if v.argues(s)), "pass")
    return v
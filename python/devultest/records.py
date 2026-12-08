"""Reads one suite's results file - the JSON Lines the kit wrote - and notes anything that makes
it untrustworthy. It never changes the file."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

SUPPORTED_FORMATS = {1}
ERROR_TYPES = {"error", "script", "shader"}


@dataclass
class ResultsFile:
    path: Path
    header: dict | None = None
    end: dict | None = None
    records: list[dict] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def of_kind(self, kind: str) -> list[dict]:
        return [r for r in self.records if r.get("kind") == kind]

    @property
    def checks(self) -> list[dict]:
        return self.of_kind("check")

    @property
    def failed_checks(self) -> list[dict]:
        return [r for r in self.checks if not r.get("ok")]

    def events(self, *types: str) -> list[dict]:
        return [r for r in self.of_kind("event") if r.get("type") in types]

    @property
    def unexpected_errors(self) -> list[dict]:
        return [e for e in self.events(*ERROR_TYPES) if not e.get("data", {}).get("expected")]

    @property
    def incomplete(self) -> list[str]:
        out = []
        for r in self.records:
            if r.get("completed") is False:
                if r.get("kind") == "group_end":
                    out.append(f"group '{r.get('suite')}: {r.get('group')}'")
                elif r.get("kind") == "suite_end":
                    out.append(f"suite '{r.get('suite')}'")
        return out


def read(path: Path) -> ResultsFile | None:
    if not path.is_file():
        return None
    results = ResultsFile(path)
    expected = 0
    with path.open(encoding="utf-8", errors="replace") as f:
        for number, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                results.problems.append(f"line {number} is not valid JSON - the file was cut off")
                break
            if not isinstance(record, dict):
                results.problems.append(f"line {number} is not a record")
                break
            if results.end is not None:
                results.problems.append(f"line {number} comes after the end record")
                break
            seq = record.get("seq")
            if seq != expected:
                results.problems.append(f"line {number} has sequence number {seq}, expected {expected}")
            expected = seq + 1 if isinstance(seq, int) else expected + 1
            kind = record.get("kind")
            if kind == "header" and results.header is None and not results.records:
                results.header = record
            elif kind == "end":
                results.end = record
            else:
                results.records.append(record)

    if results.end is not None:
        lines = len(results.records) + (1 if results.header else 0)
        if results.end.get("records") != lines:
            results.problems.append(f"the end record counts {results.end.get('records')} records, "
                                    f"the file holds {lines}")
        if results.end.get("checks") != len(results.checks):
            results.problems.append(f"the end record counts {results.end.get('checks')} checks, "
                                    f"the file holds {len(results.checks)}")
    return results
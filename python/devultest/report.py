"""Everything devultest shows a person: console lines, report.txt, report.md and junit.xml."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path

from . import records
from .diff import Moved, SuiteDiff

WORDS = {0: "PASS", 1: "FAIL", 2: "CHANGED", 3: "SETUP"}
_ONLY_CHECKS = re.compile(r"^\d+ failing checks?$")


def duration(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.1f} s"
    return f"{int(seconds // 60)} min {int(seconds % 60)} s"


def _fmt(value: object) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _params(params: dict) -> str:
    if not params:
        return ""
    return " {" + ", ".join(f"{k}={_fmt(v)}" for k, v in sorted(params.items())) + "}"


def _delta(m: Moved) -> str:
    numbers = (int, float)
    if isinstance(m.before, numbers) and isinstance(m.after, numbers) \
            and not isinstance(m.before, bool) and not isinstance(m.after, bool):
        return f"{m.after - m.before:+.3g}"
    return ""


def suite_lines(name: str, entry: dict, limit: int | None = None) -> list[str]:
    lines = [f"  {name:<12} {entry['status'].upper():<8} {entry['checks']:>5} checks  "
             f"{duration(entry['duration_s'])}"]
    if entry["status"] != "pass":
        lines += [f"      {r['text']}" for r in entry["reasons"]]
        failed = entry["failed"]
        shown = failed if limit is None else failed[:limit]
        lines += [f"      FAIL  {label}" for label in shown]
        if len(failed) > len(shown):
            lines.append(f"      … and {len(failed) - len(shown)} more")
    return lines


def diff_lines(d: SuiteDiff, limit: int | None = None) -> list[str]:
    if d.against is None:
        return [f"  {d.suite:<12} no baseline yet - devultest accept makes one"]
    if not d.differs:
        return [f"  {d.suite:<12} unchanged against {d.against}"]
    counts = [(len(d.newly_failing), "newly failing"), (len(d.fixed), "fixed"),
              (len(d.moved), "moved"), (len(d.labels), "labels changed"),
              (len(d.renamed), "probably renamed"), (len(d.appeared), "appeared"),
              (len(d.vanished), "vanished"), (len(d.new_warnings), "new warnings")]
    lines = [f"  {d.suite:<12} against {d.against}: "
             + ", ".join(f"{n} {what}" for n, what in counts if n)]

    def section(name: str, items: list[str]) -> None:
        shown = items if limit is None else items[:limit]
        lines.extend(f"      {name:<9} {item}" for item in shown)
        if len(items) > len(shown):
            lines.append(f"      {'':<9} … and {len(items) - len(shown)} more")

    section("failing", [f"{k}  ({label})" for k, label, _ in d.newly_failing])
    section("fixed", [k for k, _ in d.fixed])
    section("moved", [f"{m.key}{_params(m.params)}  {_fmt(m.before)} -> {_fmt(m.after)}"
                      + (f"  ({_delta(m)})" if _delta(m) else "") for m in d.moved])
    section("label", [f"{k}: '{a}' -> '{b}'" for k, a, b in d.labels])
    section("renamed", [f"{a} -> {b}" for a, b in d.renamed])
    section("appeared", d.appeared)
    section("vanished", d.vanished)
    section("warning", d.new_warnings)
    return lines


def diff_block(diffs: dict[str, SuiteDiff], limit: int | None = None) -> list[str]:
    lines: list[str] = []
    for d in diffs.values():
        lines += diff_lines(d, limit)
    return lines


def text(manifest: dict, diffs: dict[str, SuiteDiff]) -> str:
    git, godot = manifest["git"], manifest["godot"]
    lines = [f"run {manifest['run']}: {WORDS.get(manifest['exit'], '?')}",
             f"  {manifest['project']} on {manifest['machine']} ({manifest['platform']}), "
             f"commit {git.get('short') or 'none'}"
             + (" with uncommitted changes" if git.get("dirty") else "")
             + f", started {manifest['started']}",
             f"  Godot {godot.get('version')} ({godot.get('hash')})", ""]
    for name, entry in manifest["suites"].items():
        lines += suite_lines(name, entry)
    lines += ["", *diff_block(diffs)]
    return "\n".join(lines) + "\n"


def markdown(manifest: dict, diffs: dict[str, SuiteDiff]) -> str:
    git = manifest["git"]
    out = [f"# devultest run {manifest['run']} — {WORDS.get(manifest['exit'], '?')}", "",
           f"{manifest['project']} on **{manifest['machine']}** · commit "
           f"`{git.get('short') or 'none'}`"
           + (" (uncommitted changes)" if git.get("dirty") else "")
           + f" · {manifest['started']}", "",
           "| Suite | Status | Checks | Failed | Compared with | Changes | Time |",
           "| --- | --- | ---: | ---: | --- | ---: | ---: |"]
    for name, e in manifest["suites"].items():
        d = diffs.get(name)
        against = "—" if d is None else (d.against or "no baseline")
        changes = "" if d is None or d.against is None else str(d.changes + len(d.newly_failing))
        out.append(f"| {name} | {e['status'].upper()} | {e['checks']} | {len(e['failed'])} | "
                   f"{against} | {changes} | {duration(e['duration_s'])} |")

    for name, e in manifest["suites"].items():
        d = diffs.get(name)
        if e["status"] == "pass" and (d is None or not d.differs):
            continue
        out += ["", f"## {name}", ""]
        out += [f"- {r['text']}" for r in e["reasons"]]
        out += [f"- FAIL {label}" for label in e["failed"]]
        if d is None:
            continue
        if d.moved:
            out += ["", "| Moved | Parameters | Before | After | Change |",
                    "| --- | --- | ---: | ---: | ---: |"]
            out += [f"| `{m.key}` | {_params(m.params).strip(' {}')} | {_fmt(m.before)} | "
                    f"{_fmt(m.after)} | {_delta(m)} |" for m in d.moved]
        for title, items in (("Fixed", [f"`{k}`" for k, _ in d.fixed]),
                             ("Labels changed", [f"`{k}`: {a} → {b}" for k, a, b in d.labels]),
                             ("Probably renamed", [f"`{a}` → `{b}`" for a, b in d.renamed]),
                             ("Appeared", [f"`{i}`" for i in d.appeared]),
                             ("Vanished", [f"`{i}`" for i in d.vanished]),
                             ("New warnings", d.new_warnings)):
            if items:
                out += ["", f"**{title}**", ""] + [f"- {i}" for i in items]
    return "\n".join(out) + "\n"


def junit(manifest: dict, folder: Path) -> str:
    root = ET.Element("testsuites", name=f"devultest {manifest['run']}")
    for name, entry in manifest["suites"].items():
        results = records.read(folder / f"{name}.jsonl")
        checks = results.checks if results else []
        broken = entry["status"] in ("setup", "timeout", "crash")
        others = [r["text"] for r in entry["reasons"] if not _ONLY_CHECKS.match(r["text"])]
        suite = ET.SubElement(
            root, "testsuite", name=name, tests=str(len(checks) + 1),
            failures=str(sum(1 for c in checks if not c.get("ok"))
                         + (1 if others and not broken else 0)),
            errors=str(1 if broken else 0), time=f"{entry['duration_s']:.2f}")
        for c in checks:
            case = ET.SubElement(suite, "testcase", classname=f"{name}.{c.get('group') or name}",
                                 name=str(c.get("label", "")))
            if not c.get("ok"):
                ET.SubElement(case, "failure", message=str(c.get("detail") or "failed"))
        whole = ET.SubElement(suite, "testcase", classname=name, name="(the suite as a whole)")
        if broken:
            ET.SubElement(whole, "error", message=entry["status"]).text = "\n".join(others)
        elif others:
            ET.SubElement(whole, "failure", message=others[0]).text = "\n".join(others)
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n"
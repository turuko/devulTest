"""Compares two snapshots of one suite - a run against its baseline, or against another run - and
sorts every difference into a kind a person can act on."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Moved:
    key: str
    params: dict
    before: object
    after: object
    unit: str


@dataclass
class SuiteDiff:
    suite: str
    against: str | None                              # "the baseline", "run …", or None: nothing to compare
    failing: list[tuple[str, str, bool]] = field(default_factory=list)   # key, label, newly failing
    fixed: list[tuple[str, str]] = field(default_factory=list)           # key, label
    moved: list[Moved] = field(default_factory=list)
    labels: list[tuple[str, str, str]] = field(default_factory=list)     # key, before, after
    renamed: list[tuple[str, str]] = field(default_factory=list)         # key before, key after
    appeared: list[str] = field(default_factory=list)
    vanished: list[str] = field(default_factory=list)
    new_warnings: list[str] = field(default_factory=list)

    @property
    def changes(self) -> int:
        """What accepting this run would change in the baseline, failures aside."""
        return (len(self.fixed) + len(self.moved) + len(self.labels) + len(self.renamed)
                + len(self.appeared) + len(self.vanished) + len(self.new_warnings))

    @property
    def newly_failing(self) -> list[tuple[str, str, bool]]:
        return [f for f in self.failing if f[2]]

    @property
    def differs(self) -> bool:
        return self.changes > 0 or bool(self.newly_failing)


def same(a: object, b: object, tolerance: float = 0.0) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b if tolerance <= 0.0 else abs(a - b) <= tolerance
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same(x, y, tolerance) for x, y in zip(a, b))
    return a == b


def compare(suite: str, now: dict, before: dict | None, tolerances: dict[str, float],
            against: str) -> SuiteDiff:
    d = SuiteDiff(suite, against if before is not None else None)
    old_checks = before["checks"] if before else {}
    for key, c in now["checks"].items():
        if not c["ok"]:
            was = old_checks.get(key)
            d.failing.append((key, c["label"], was is None or was["ok"]))
    if before is None:
        return d

    new_checks = now["checks"]
    for key in sorted(old_checks.keys() & new_checks.keys()):
        old, new = old_checks[key], new_checks[key]
        if not old["ok"] and new["ok"]:
            d.fixed.append((key, new["label"]))
        if old["label"] != new["label"]:
            d.labels.append((key, old["label"], new["label"]))

    gone = sorted(old_checks.keys() - new_checks.keys())
    came = sorted(new_checks.keys() - old_checks.keys())
    spots = {(old_checks[k]["group"], old_checks[k]["place"]): k for k in gone}
    for k in list(came):
        match = spots.pop((new_checks[k]["group"], new_checks[k]["place"]), None)
        if match is not None:
            d.renamed.append((match, k))
            gone.remove(match)
            came.remove(k)
    d.vanished += [f"check {k}" for k in gone]
    d.appeared += [f"check {k}" for k in came]

    old_measures, new_measures = before["measures"], now["measures"]
    for ident in sorted(old_measures.keys() & new_measures.keys()):
        a, b = old_measures[ident], new_measures[ident]
        if not same(a["value"], b["value"], tolerances.get(b["key"], 0.0)):
            d.moved.append(Moved(b["key"], b["params"], a["value"], b["value"], b["unit"]))
    d.vanished += [f"measure {i}" for i in sorted(old_measures.keys() - new_measures.keys())]
    d.appeared += [f"measure {i}" for i in sorted(new_measures.keys() - old_measures.keys())]

    d.new_warnings = sorted(set(now["warnings"]) - set(before.get("warnings", [])))
    return d


def as_json(d: SuiteDiff) -> dict:
    """The whole diff, as the coordinator indexes it - what report.txt says, as fields."""
    return {
        "against": d.against,
        "failing": [{"key": k, "label": label, "newly": newly} for k, label, newly in d.failing],
        "fixed": [{"key": k, "label": label} for k, label in d.fixed],
        "moved": [{"key": m.key, "params": m.params, "before": m.before, "after": m.after,
                   "unit": m.unit} for m in d.moved],
        "labels": [{"key": k, "before": a, "after": b} for k, a, b in d.labels],
        "renamed": [{"before": a, "after": b} for a, b in d.renamed],
        "appeared": d.appeared, "vanished": d.vanished, "new_warnings": d.new_warnings,
    }
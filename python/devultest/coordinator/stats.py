"""Provenance statistics (4b step 3, decision 130): how each model does - per model and harness,
and per skill version - from what the coordinator already keeps: results, rejections, leases,
comparisons and the developer's verdicts. Read-only."""
from __future__ import annotations

import sqlite3
from collections import defaultdict

from . import crosscheck, harnesses

FAILED = ("failed", "timeout")


def compute(db: sqlite3.Connection, project: str, since: str) -> dict:
    results = {r["id"]: r for r in db.execute(
        """SELECT r.* FROM results r JOIN items i ON i.id = r.item_id
           WHERE i.project = ? AND r.created >= ?""", (project, since))}
    verdicts = {}
    for r in results.values():
        if r["item_id"] not in verdicts:
            verdicts[r["item_id"]] = crosscheck.verdict(db, r["item_id"])

    models: dict[tuple, dict] = defaultdict(_row)
    skills: dict[str, dict] = defaultdict(_row)
    for r in results.values():
        for row in (models[_key(r["model"], r["harness"])], skills[_skill(r["skill_version"])]):
            row["first" if r["pass"] == "first" else "check"] += 1
            v = verdicts.get(r["item_id"])
            if v is not None:
                _judge(row, v["scores"][r["id"]])

    for x in db.execute("""SELECT x.* FROM rejections x JOIN items i ON i.id = x.item_id
                           WHERE i.project = ? AND x.created >= ?""", (project, since)):
        models[_key(x["model"], x["harness"])]["rejected"] += 1
        skills[_skill(x["skill_version"])]["rejected"] += 1

    for lease in db.execute("""SELECT * FROM leases WHERE project = ? AND started >= ? AND pass NOT IN ('trial', 'fix', 'review')
                               AND status NOT IN ('starting', 'running')""", (project, since)):
        row = models[_key(lease["model"], f"{lease['harness']} ({lease['auth']})")]
        row["leases"] += 1
        row["failed"] += lease["status"] in FAILED
        if lease["cost_usd"] is not None:
            row["cost"].append(lease["cost_usd"])
        if lease["seconds"] is not None:
            row["seconds"].append(lease["seconds"])

    pairs: dict[tuple, dict] = defaultdict(lambda: {"compared": 0, "agreed": 0, "judged": 0, "both_right": 0,
                                                    "one_right": 0, "both_wrong": 0})
    for c in db.execute("SELECT * FROM comparisons WHERE created >= ?", (since,)):
        first, check = results.get(c["first_id"]), results.get(c["check_id"])
        if first is None or check is None:
            continue
        for side in (first, check):
            row = models[_key(side["model"], side["harness"])]
            row["compared"] += 1
            row["agreed"] += c["agreed"]
            skills[_skill(side["skill_version"])]["compared"] += 1
            skills[_skill(side["skill_version"])]["agreed"] += c["agreed"]
        pair = pairs[(_key(first["model"], first["harness"]), _key(check["model"], check["harness"]))]
        pair["compared"] += 1
        pair["agreed"] += c["agreed"]
        v = verdicts.get(c["item_id"])
        if v is not None:
            right = sum(bool(v["scores"][x["id"]]["classification"]) for x in (first, check))
            pair["judged"] += 1
            pair[("both_wrong", "one_right", "both_right")[right]] += 1

    return {"project": project, "since": since,
            "models": [{"model": k[0], "harness": k[1], **_finish(v)} for k, v in sorted(models.items())],
            "skills": [{"skill": k, **_finish(v)} for k, v in sorted(skills.items())],
            "pairs": [{"first": _label(a), "check": _label(b),
                       "family": _family(a[1], b[1]), **v} for (a, b), v in sorted(pairs.items())]}


def _row() -> dict:
    return {"first": 0, "check": 0, "rejected": 0, "leases": 0, "failed": 0, "cost": [], "seconds": [],
            "compared": 0, "agreed": 0, "judged": 0,
            "right": {"classification": 0, "recommendation": 0, "commit": 0}, "commit_judged": 0}


def _judge(row: dict, score: dict) -> None:
    row["judged"] += 1
    row["right"]["classification"] += bool(score["classification"])
    row["right"]["recommendation"] += bool(score["recommendation"])
    if score["commit"] is not None:
        row["commit_judged"] += 1
        row["right"]["commit"] += bool(score["commit"])


def _finish(row: dict) -> dict:
    cost, seconds = row.pop("cost"), row.pop("seconds")
    return {**row, "mean_cost_usd": round(sum(cost) / len(cost), 4) if cost else None,
            "mean_seconds": round(sum(seconds) / len(seconds), 1) if seconds else None}


def _key(model: str | None, harness: str | None) -> tuple[str, str]:
    return harnesses.canonical(model) or "-", harness or "-"


def _label(key: tuple[str, str]) -> str:
    """'sonnet (api-key)' for a lease's result, 'opus (claude-code)' for a self-reported one."""
    model, harness = key
    inner = harness[harness.find("(") + 1:-1] if harness.endswith(")") and "(" in harness else harness
    return f"{model} ({inner})"


def _skill(version: str) -> str:
    """A skill version's own part: '0.9.5+ef11485.19ec87f' is ef11485 - the project's commit after
    it changes with every game commit, so it does not group."""
    if "+" not in version or "." not in version.split("+", 1)[1]:
        return version.split("+", 1)[0] + " (before skill hashes)"     # 0.8.0+<game commit>: no hash to group by
    return version.split("+", 1)[1].split(".", 1)[0]


def _family(a: str, b: str) -> str:
    fa, fb = harnesses.family(a), harnesses.family(b)
    return "unknown" if fa is None or fb is None else ("same" if fa == fb else "cross")
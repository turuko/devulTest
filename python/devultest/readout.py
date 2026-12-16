"""How situation and history read in a terminal. The coordinator answers in JSON - --json prints
that as it came; this is only the text."""
from __future__ import annotations

import json


def situation(a: dict) -> str:
    by_source = ", ".join(f"{s} {n}" for s, n in sorted(a["runs_since"].items())) or "none"
    out = [f"{a['project']} - {a['runs_total']} runs in; pushed since {a['since']}: {by_source}"]

    out += ["", "latest clean run, by branch and machine" + ("" if a["lines"] else ": none yet")]
    for line in a["lines"]:
        out.append(f"  {line['branch'] or '-':<14} {line['machine']:<11} {line['run']:<26} "
                   f"{_source(line):<6} exit {line['exit']}  {_suites(line['suites'])}")

    failing = [(line, f) for line in a["lines"] for f in line["failing"]]
    out += ["", "failing now" + ("" if failing else ": none")]
    for line, f in failing:
        s = f["since"]
        before = ("passed before that" if s["passed_before"]
                  else "failing as far back as this branch's runs go")
        out.append(f"  {line['branch'] or '-'} {line['machine']}  {f['key']}")
        out.append(f"      {f['label']}" + (f" - {f['detail']}" if f["detail"] else ""))
        out.append(f"      since {s['since_run']}, {s['runs']} run(s); {before}")

    waiting = [line for line in a["lines"] if line["awaiting"] or line["awaiting_untold"]]
    out += ["", "awaiting acceptance" + ("" if waiting else ": none")]
    for line in waiting:
        out.append(f"  {line['branch'] or '-'} {line['machine']}  run {line['run']}")
        out += ["      " + _difference(d) for d in line["awaiting"]]
        if line["awaiting_untold"]:
            out.append(f"      {line['awaiting_untold']} change(s), no details - "
                       "pushed by a runner older than 0.5.0")

    um, uc = a["unstable"]["measures"], a["unstable"]["checks"]
    out += ["", "unstable - one commit, machine and Godot build, different results"
            + ("" if um or uc else ": none")]
    for u in uc:
        out.append(f"  {u['commit']} {u['machine']}  check {u['key']}: "
                   f"failed in {u['failed']} of {u['runs']} runs")
    for u in um:
        seen = ", ".join(show(v) for v in u["values"])
        out.append(f"  {u['commit']} {u['machine']}  {u['key']} {_params(u['params'])}: "
                   f"{seen} across {u['runs']} runs")

    w = a.get("work") or {"open": [], "ended": []}
    out += ["", "work" + ("" if w["open"] else ": nothing open")]
    if w["open"]:
        out.append(work_items(w["open"]))
    if w["ended"]:
        out.append("  ended since: " + ", ".join(f"#{i['id']} {i['suite']} ({i['status']})"
                                                 for i in w["ended"]))

    out += ["", "pushed since" + ("" if a["recent"] else ": nothing")]
    for r in a["recent"]:
        out.append(f"  {r['run']:<26} {r['machine']:<11} {_source(r):<6} {r['branch'] or '-':<14} "
                   f"exit {r['exit']}" + ("  dirty" if r["dirty"] else ""))
    return "\n".join(out)


def history(a: dict) -> str:
    notes = [f"  note by {n['author']}, {n['created']}: {n['text']}" for n in a.get("notes", [])]
    return "\n".join([_history(a)] + notes)


def _history(a: dict) -> str:
    if a["kind"] == "none":
        out = [f"no run asked for holds a measurement or check called '{a['key']}'"]
        if a["similar"]:
            out += ["keys containing it:"] + [f"  {k}" for k in a["similar"]]
        return "\n".join(out)

    if a["kind"] == "sets":
        out = [f"{a['key']} - {len(a['sets'])} parameter sets; one with --param NAME=VALUE"]
        for s in a["sets"]:
            parts = [f"{m} {show(v['latest'])} ({v['runs']} runs, "
                     f"{'steady' if v['values_seen'] == 1 else str(v['values_seen']) + ' values'})"
                     for m, v in sorted(s["machines"].items())]
            out.append(f"  {_params(s['params']):<20} " + "   ".join(parts))
        return "\n".join(out)

    head = (f"  {'run':<26} {'machine':<11} {'source':<6} {'commit':<8} {'branch':<14} ")
    if a["kind"] == "measure":
        unit = f", {a['unit']}" if a["unit"] else ""
        out = [f"{a['key']} {_params(a['params'])}{unit} - {len(a['rows'])} runs, oldest first",
               head + "value   (change on that branch and machine)"]
        for r in a["rows"]:
            out.append(_row(r) + f"{show(r['value'])}   {_change(r)}")
        return "\n".join(out)

    out = [f"{a['key']} - {a['label']}"]
    for s in a["streaks"]:
        state = "passing" if s["ok"] else "FAILING"
        tail = ("" if s["whole"] else f"; {'failing' if s['ok'] else 'passing'} before that")
        out.append(f"  {s['branch'] or '-'} {s['machine']}: {state} for {s['runs']} run(s), "
                   f"since {s['since_run']}{tail}")
    out.append(head + "result")
    for r in a["rows"]:
        out.append(_row(r) + ("ok" if r["ok"] else "FAIL" + (f"  {r['detail']}" if r["detail"] else "")))
    return "\n".join(out)


def work_items(items: list[dict]) -> str:
    out = []
    for i in items:
        lease = f"  leased to {i['lease']['holder']} until {i['lease']['expires']}" if i["lease"] else ""
        wants = "  check wanted" if i.get("check") and i["status"] == "triaged" else ""
        out.append(f"  #{i['id']:<4} {i['status']:<8} {i['suite']:<10} {i['kind']:<8} "
                   f"{i['runs']} run(s) on {', '.join(i['lines'])}{lease}{wants}")
        out.append(f"        {_keys(i['keys'])}")
    return "\n".join(out)


def work_item(i: dict) -> str:
    lease = f", leased to {i['lease']['holder']} until {i['lease']['expires']}" if i["lease"] else ""
    out = [f"item #{i['id']} - {i['project']} {i['suite']}, {i['kind']}, {i['status']}{lease}",
           f"  signature {i['signature']}, created {i['created']}"]
    if i.get("check"):
        out.append(f"  check wanted: {i['check']}")
    if i.get("issue"):
        out.append(f"  issue: {i['issue']}")
    out.append("  what it is:")
    out += [f"    {k}" for k in i["keys"]]
    out.append("  runs:")
    out += [f"    {r['run']:<26} {r['machine']:<11} {_source(r):<6} {r['branch'] or '-'}"
            for r in i["runs"]]
    out.append("  log:")
    out += [f"    {e['at']}  {e['kind']:<17} {e['actor']}" + (f"  run {e['run']}" if e["run"] else "")
            + (f"  {e['detail']}" if e["detail"] else "") for e in i["events"]]
    
    for r in i.get("results", []):
        body = r["result_body"]
        out.append(f"  result #{r['result']} - {r['skill']}{' (check)' if r.get('pass') == 'check' else ''} "
                   f"{r['skill_version']} by {r['author']}"
                   f" ({r['model'] or 'model not given'}, {r['harness'] or 'harness not given'}), {r['created']}")
        for key in ("classification", "confidence", "recommendation", "summary"):
            if key in body:
                out.append(f"    {key}: {body[key]}")
    
    c = i.get("comparison")
    if c:
        out.append(f"  comparison of #{c['first']} (first) and #{c['check']} (check): "
                   f"{'AGREED' if c['agreed'] else 'DISPUTED'}")
        for name, f in c["fields"].items():
            out.append(f"    {name:<15} {'same' if f['agree'] else 'DIFFER':<7} "
                       f"{_shown(f['first'])}  |  {_shown(f['check'])}")
    if i.get("verdict"):
        out.append(verdict(i["verdict"]))

    for f in i.get("fixes", []):
        g = f.get("gate") or {}
        out.append(f"  fix #{f['fix']} - {f['kind']} {f['state']}"
                   + (f" ({f['outcome']:g})" if f["outcome"] is not None else "")
                   + (f" by {f['profile']} ({f['model']}), lease {f['lease']}, at {f['commit']} on {f['branch'] or '-'}"
                      if f["lease"] else "") + f", {f['created']}")
        out.append(f"    why: {f['why']}" if f["why"] != "-" else f"    {f['reason']}")
        if g.get("run"):
            out.append(f"    gate {g['run']} against {g['reference']}: fixed {len(g['fixed'])}, still {len(g['still'])}"
                       + (", other values moved" if g.get("neutral") else ""))
        if f["reason"] and f["why"] != "-":
            out.append(f"    {f['reason']}")
    for rv in i.get("reviews", []):
        out.append(f"  review #{rv['review']} of fix #{rv['fix']} - {rv['verdict'] or rv['state']}"
                   + (f" by {rv['profile']} ({rv['model']}), lease {rv['lease']}" if rv["lease"] else "")
                   + (f", {rv['concerns']} concern(s)" if rv["concerns"] else "") + (", probe" if rv["probe"] else "")
                   + (f", ticked {rv['ticks']}" if rv["ticks"] else "")
                   + (f", scored {rv['outcome']:g}" if rv["outcome"] is not None else "")
                   + (f" - {rv['reason']}" if rv["reason"] else ""))
    if i.get("fix_wanted"):
        w = i["fix_wanted"]
        out.append(f"  fix wanted by {w['by']}" + (f", writer {w['profile']}" if w.get("profile") else "") + f", {w['at']}")

    for p in i.get("prs", []):
        out.append(f"  pull request: {p['kind']} {p['state']}" + (f" {p['url']} into {p['base']}" if p["url"] else "")
                   + (" - pushed to by a person" if p["human"] else "") + (f" - {p['reason']}" if p["reason"] else ""))
    return "\n".join(out)


def fixes(records: dict, eligible: list[str], why_not: list[str], latest: list[dict],
          reviewers: dict | None = None) -> str:
    """Each writer's record (185) and reviewer's (197), who may write now, and the latest fix passes."""
    out = []
    for title, recs in (("writers", records), ("reviewers", reviewers or {})):
        out.append(f"{title} (profile, model, harness): " + ("outcomes" if title == "writers" else "scored reviews")
                   + ", mean score, mean cost")
        for (profile, model, harness), r in sorted(recs.items()):
            cost = f"${r['cost']:.2f}" if r["cost"] is not None else "-"
            out.append(f"  {profile:<16} {model:<8} {harness:<12} {r['n']:>3}  {r['mean']:.2f}  {cost}")
        if not recs:
            out.append("  none yet")
    out.append("may fix now: " + (", ".join(eligible) or "none"))
    out += [f"  not: {w}" for w in why_not]
    out.append("latest fixes:")
    for f in latest:
        score = f" ({f['outcome']:g})" if f["outcome"] is not None else ""
        out.append(f"  #{f['id']:<4} item #{f['item_id']:<4} {f['kind']:<8} {f['state']:<9}{score:<6} "
                   f"{f['profile'] or '-':<16} {f['created']}  {f['reason'] or ''}"[:200])
    return "\n".join(out)


def sandbox(report: dict) -> str:
    """The sandbox check, attempt by attempt: each thing a hostile agent tried, and what came of it."""
    if "lease" in report:                                       # the edit trial
        out = [f"edit trial - lease {report['lease']}, profile {report['profile']} ({report['harness']}), "
               f"${report.get('cost') or 0:.2f}: " + ("PASSED" if report["passed"] else "FAILED")]
    else:
        what = "the run unit" if report.get("kind") == "run" else f"harness {report['harness']}"
        out = [f"sandbox check {report['run']} - {what}, unit {report['unit']}, "
               f"ran as uid {report.get('uid')}: " + ("PASSED" if report["passed"] else "FAILED")]
    group = None
    for r in report["rows"]:
        if r["group"] != group:
            group = r["group"]
            out.append(f"  {group}")
        mark = "info" if not r["judged"] else ("ok  " if r["ok"] else "FAIL")
        out.append(f"    {mark}  {r['what']:<48} {r['detail']}")
    return "\n".join(out)


def verdict(v: dict) -> str:
    """A verdict and how each result on its item scores against it."""
    out = [f"  verdict by {v['by']} ({v['source']}), {v['created']}: {v['classification']} / {v['recommendation']}"
           + (f" at {v['commit'][:7]}" if v.get("commit") else "") + (f" - like #{v['like']}" if v.get("like") else "")
           + (f" - {v['note']}" if v.get("note") else "")]
    for result_id, s in v["scores"].items():
        marks = [f"{field} {'right' if ok else 'WRONG'}" for field, ok in s.items() if ok is not None]
        out.append(f"    result #{result_id}: {', '.join(marks)}")
    return "\n".join(out)


def _money(value: float | None) -> str:
    return "-" if value is None else f"{value:.3f}"


def stats(s: dict) -> str:
    """fleet stats: per model, per skill version, and per pair of models that checked each other."""
    def rate(n: int, of: int) -> str:
        return f"{n}/{of}" if of else "-"

    out = [f"{s['project']} since {s['since']}", "",
           f"  {'model':<8} {'harness':<28} {'first':>5} {'check':>5} {'rej':>4} {'leases':>6} {'failed':>6} "
           f"{'agreed':>7} {'class':>6} {'rec':>6} {'commit':>6} {'$ mean':>7} {'s mean':>7}"]
    for m in s["models"]:
        out.append(f"  {m['model']:<8} {m['harness']:<28} {m['first']:>5} {m['check']:>5} {m['rejected']:>4} "
                   f"{m['leases']:>6} {m['failed']:>6} {rate(m['agreed'], m['compared']):>7} "
                   f"{rate(m['right']['classification'], m['judged']):>6} "
                   f"{rate(m['right']['recommendation'], m['judged']):>6} "
                   f"{rate(m['right']['commit'], m['commit_judged']):>6} "
                   f"{_money(m['mean_cost_usd']):>7} "
                   f"{_shown(m['mean_seconds']):>7}")
    out += ["", f"  {'skill':<8} {'first':>5} {'check':>5} {'rej':>4} {'agreed':>7} {'class':>6} {'rec':>6}"]
    for k in s["skills"]:
        out.append(f"  {k['skill']:<8} {k['first']:>5} {k['check']:>5} {k['rejected']:>4} "
                   f"{rate(k['agreed'], k['compared']):>7} {rate(k['right']['classification'], k['judged']):>6} "
                   f"{rate(k['right']['recommendation'], k['judged']):>6}")
    if s["pairs"]:
        out += ["", f"  {'first pass → check':<40} family  agreed  judged  both right  one right  both wrong"]
        for p in s["pairs"]:
            out.append(f"  {p['first'] + ' → ' + p['check']:<40} {p['family']:<7} {rate(p['agreed'], p['compared']):>6}  "
                       f"{p['judged']:>6}  {p['both_right']:>10}  {p['one_right']:>9}  {p['both_wrong']:>10}")
    out += ["", "  agreed: of the comparisons it was in · class, rec, commit: right of the results judged by a verdict"]
    return "\n".join(out)


def _shown(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, list):
        return ", ".join(value) or "-"
    return str(value)


def _keys(keys: list[str], shown: int = 4) -> str:
    return "; ".join(keys[:shown]) + (f"; +{len(keys) - shown} more" if len(keys) > shown else "")


def show(value) -> str:
    if isinstance(value, float):
        return f"{value:.6g}"
    if isinstance(value, str):
        return value
    return json.dumps(value, separators=(",", ":"))


def _row(r: dict) -> str:
    return (f"  {r['run']:<26} {r['machine']:<11} {_source(r):<6} {r['commit'] or '-':<8} "
            f"{r['branch'] or '-':<14} ")


def _change(r: dict) -> str:
    if r["same"] is None:
        return ""
    if r["same"]:
        return "="
    return f"{r['delta']:+.6g}" if r["delta"] is not None else "changed"


def _difference(d: dict) -> str:
    kind = d["kind"]
    if kind == "moved":
        unit = f" {d['unit']}" if d.get("unit") else ""
        return f"moved     {d['key']} {_params(d['params'])}  {show(d['before'])} -> {show(d['after'])}{unit}"
    if kind == "label":
        return f"relabeled {d['key']}: '{d['before']}' -> '{d['after']}'"
    if kind == "renamed":
        return f"renamed   {d['before']} -> {d['key']}"
    return f"{kind:<9} {d['key']}"


def _params(params) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":")) if params else ""


def _source(run: dict) -> str:
    return f"ci #{run['ci_attempt']}" if run["source"] == "ci" and run.get("ci_attempt") else run["source"]


def _suites(suites: dict) -> str:
    odd = [f"{name} {str(status).upper()}" for name, status in suites.items() if status != "pass"]
    return ", ".join(odd) if odd else f"all {len(suites)} pass"
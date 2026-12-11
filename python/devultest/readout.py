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
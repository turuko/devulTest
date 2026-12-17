"""devultest fleet: administration, on the coordinator's own machine - never an MCP tool (75)."""
from __future__ import annotations

import sqlite3

from .. import readout
from ..errors import EXIT_CLEAN, Refused, SetupError
from . import agents, lessons, queries, runs, stats, store, verdicts, work, issues, prs, sandbox, trial, fixes, fixprs, reviews, ledger
from .settings import Settings


def main(args, settings: Settings) -> int:
    with store.connect(settings.database) as db:
        match args.fleet_command:
            case "token-add":
                try:
                    token = store.add_token(db, args.name, args.scope)
                except sqlite3.IntegrityError as e:
                    raise Refused(f"a token called '{args.name}' exists - revoke it, or choose "
                                  "another name") from e
                print(f"token '{args.name}' ({', '.join(sorted(set(args.scope)))}), shown once:")
                print(token)
            case "tokens":
                for row in store.tokens(db):
                    state = f"revoked {row['revoked']}" if row["revoked"] else "live"
                    print(f"  {row['name']:<20} {row['scopes']:<12} created {row['created']}  {state}")
            case "token-revoke":
                if not store.revoke_token(db, args.name):
                    raise SetupError(f"no live token called '{args.name}'")
                print(f"revoked '{args.name}'")
            case "runs":
                for row in store.recent_runs(db, args.limit):
                    source = row["source"] + (f" #{row['ci_attempt']}" if row["ci_attempt"] else "")
                    print(f"  {row['run']:<26} {row['machine']:<11} {source:<6} "
                          f"{row['branch'] or '-':<14} exit {row['exit']}   {row['suite_list'] or ''}")
            case "work":
                _work(db, args, settings)
            case "agents":
                drained = agents.get_state(db, "drained") == "1"
                cap = settings.fleet.daily_usd if settings.fleet else 0
                print(f"  fleet {'DRAINED' if drained else 'running'} - spent today ${agents.spent_today(db):.2f} "
                      f"of ${cap:.2f}")
                for name, profile in settings.profiles.items():
                    fallback = agents.get_state(db, f"fallback:{name}") == "1"
                    standin = any(p.fallback_for == name and p.enabled for p in settings.profiles.values())
                    state = ("" if not fallback else " - ON FALLBACK" if standin else
                             f" - OUT OF CREDIT, until `fleet resume {name}`")
                    print(f"  profile {name:<16} {profile.model:<20} {profile.auth:<12} "
                          f"{'enabled' if profile.enabled else 'disabled'}{state}")
                for row in agents.recent(db, args.limit):
                    cost = f"${row['cost_usd']:.2f}" if row["cost_usd"] is not None else "-"
                    said = " - ".join(s for s in ("UNCOUNTED by the proxy" if ledger.uncounted(db, row) else "",
                                                  row["reason"] or "") if s)
                    print(f"  lease {row['id']:<4} item #{row['item_id']:<4} {row['pass']:<5} {row['profile']:<16} {row['status']:<8} "
                          f"{cost:>7} {row['started']}  {said}")
            case "drain":
                agents.set_state(db, "drained", "1")
                print("drained - no new agents start; running ones finish")
            case "resume":
                if args.profile:
                    agents.set_state(db, f"fallback:{args.profile}", None)
                    print(f"{args.profile} is primary again")
                else:
                    agents.set_state(db, "drained", None)
                    print("resumed - agents start again")
            case "stop":
                print(f"stopped lease(s): {agents.stop_all(settings) or 'none running'}")
            case "launch":
                print(agents.launch(settings, args.item, args.profile, "fleet"))
            case "issues":
                db.commit()                        # the pass opens its own connections
                done = issues.sync(settings)
                print(f"opened {done['opened']} issue(s), brought {done['synced']} up to date"
                      + "".join(f"\n  {e}" for e in done["errors"]))
            case "stats":
                print(readout.stats(stats.compute(db, queries.project_of(db, settings.projects, args.project),
                                                  queries.since_time(args.since))))
            case "lessons":
                if args.file:
                    print(f"filed {lessons.file_pending(settings)} pending lesson(s)")
                if args.refresh:
                    print(f"{lessons.refresh(settings)} lesson(s) changed on GitHub")
                for row in lessons.recent(db, args.all):
                    where = row["target"] + (f"/{row['skill']}" if row["skill"] else "")
                    print(f"  {row['id']:<4} {row['status']:<9} {where:<14} {row['half']:<8} by {row['author']:<14} "
                          f"{row['url'] or row['last_error'] or ''}")
                    print(f"       {row['text'].strip().splitlines()[0][:100]}")
                    if row["pr_state"]:
                        print(f"       edit: PR {row['pr_state']}" + (f" {row['pr_url']}" if row["pr_url"] else "")
                              + (f" - {row['pr_reason']}" if row["pr_reason"] else ""))
            case "sandbox-check":
                db.commit()                        # the check opens its own connections
                if args.trial:
                    print(readout.sandbox(trial.run(settings, args.profile, args.item, args.suite)))
                else:
                    print(readout.sandbox(sandbox.run(settings, args.harness, kind=sandbox.KINDS[args.unit])))
            case "fixes":
                candidates, why_not = fixes.eligible(db, settings)
                print(readout.fixes(fixes.records(db), [p.name for p in candidates], why_not,
                                    [dict(r) for r in db.execute("SELECT * FROM fixes ORDER BY id DESC LIMIT ?",
                                                                 (args.limit,))], reviews.records(db)))
            case "queue":
                for row in runs.recent(db, args.limit):
                    what = row["run"] or row["reason"] or ""
                    print(f"  #{row['id']:<4} {row['status']:<11} {row['project']} {row['ref']:<16} "
                          f"by {row['requested_by']:<12} {row['created']}  {what}")
    return EXIT_CLEAN


def _work(db, args, settings: Settings) -> None:
    work.expire_leases(db)
    match args.work_command:
        case "list":
            found = work.items(db, statuses=None if args.all else work.LIVE)
            print(readout.work_items(found) if found else "no open or triaged items")
        case "show":
            print(readout.work_item(work.show(db, args.id)))
        case "claim":
            if args.minutes < 1:
                raise Refused("a lease lasts at least a minute")
            expires = work.claim(db, args.id, args.holder, args.minutes)
            print(f"item #{args.id} leased to {args.holder} until {expires}")
        case "release":
            work.release(db, args.id, args.holder, args.reason)
            print(f"item #{args.id} released by {args.holder}")
        case "close":
            work.close(db, args.id, "fleet", args.reason)
            print(f"item #{args.id} closed")
        case "reopen":
            work.reopen(db, args.id, "fleet")
            print(f"item #{args.id} reopened")
        case "check":
            print(f"item #{args.id} wants a check: {work.want_check(db, args.id, 'fleet', args.reason)}")
        case "issue":
            work.want_issue(db, args.id, "fleet")
            print(f"item #{args.id} will have an issue on the next pass (or run: fleet issues)")
        case "verdict":
            given = verdicts.give(db, settings, args.id, "fleet", "fleet", like=args.like,
                                  classification=args.classification, recommendation=args.recommendation,
                                  commit=args.commit, note=args.note)
            print(readout.verdict(given))
        case "baseline":
            db.commit()                        # the build opens its own connections
            built = prs.build_now(settings, args.id, "fleet")
            print(f"item #{args.id}: baseline PR {built['state']}"
                  + (f" - {built['url']}" if built.get("url") else "") + (f" - {built['reason']}" if built.get("reason") else ""))
        case "fixpr":
            db.commit()                        # the build opens its own connections
            built = fixprs.build_now(settings, args.id, "fleet")
            print(f"item #{args.id}: fix PR {built['state']}"
                  + (f" - {built['url']}" if built.get("url") else "") + (f" - {built['reason']}" if built.get("reason") else ""))
        case "fix":
            print(f"item #{args.id}: fix wanted - {fixes.want(db, settings, args.id, 'fleet', args.profile)}; "
                  "the dispatcher starts it within the fleet's limits")
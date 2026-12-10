"""devultest fleet: administration, on the coordinator's own machine - never an MCP tool (75)."""
from __future__ import annotations

import sqlite3

from .. import readout
from ..errors import EXIT_CLEAN, Refused, SetupError
from . import lessons, runs, store, work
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
                _work(db, args)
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
            case "queue":
                for row in runs.recent(db, args.limit):
                    what = row["run"] or row["reason"] or ""
                    print(f"  #{row['id']:<4} {row['status']:<11} {row['project']} {row['ref']:<16} "
                          f"by {row['requested_by']:<12} {row['created']}  {what}")
    return EXIT_CLEAN


def _work(db, args) -> None:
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
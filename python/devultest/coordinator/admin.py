"""devultest fleet: administration, on the coordinator's own machine - never an MCP tool (75)."""
from __future__ import annotations

import sqlite3

from ..errors import EXIT_CLEAN, Refused, SetupError
from . import store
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
    return EXIT_CLEAN
"""Each lease's spend, as the model proxy measures it (211): the token counts of every answer the
provider sends, priced from the config's table and kept against the lease - so a lease's budget holds
whatever its harness, the daily cap counts the same figures, and a harness's own report is kept only
to compare. A model a lease calls that has no price of its own (a harness's side calls) is charged at
its profile's model's price - never under."""
from __future__ import annotations

import sqlite3

from ..errors import Refused
from . import harnesses, store
from .settings import Settings

COUNTS = ("input", "cached", "cache_write", "output")
LIMIT = 50_000_000                  # tokens in one answer past which a count is not believed


def live(db: sqlite3.Connection, token: str) -> sqlite3.Row | None:
    """The live lease a token is - or None."""
    name = store.check_token(db, token, "read")
    if name is None:
        return None
    return db.execute("SELECT * FROM leases WHERE token_name = ? AND status IN ('starting', 'running')",
                      (name,)).fetchone()


def spent(db: sqlite3.Connection, lease_id: int) -> float | None:
    """What the proxy has counted for a lease, or None if it has counted nothing."""
    row = db.execute("SELECT count(*), coalesce(sum(cost_usd), 0) FROM usage WHERE lease_id = ?", (lease_id,)).fetchone()
    return row[1] if row[0] else None


def uncounted(db: sqlite3.Connection, lease: sqlite3.Row) -> bool:
    """An ended api-key lease its harness says cost money, of which the proxy counted nothing - its
    spend was taken from the harness, and its budget was never held."""
    return (lease["auth"] == "api-key" and lease["status"] not in ("starting", "running")
            and (lease["reported_usd"] or 0) > 0 and spent(db, lease["id"]) is None)


def over(db: sqlite3.Connection, lease: sqlite3.Row) -> str | None:
    """Why the lease may not ask the model again - its budget spent - or None."""
    if lease["budget_usd"] is None:
        return None
    used = spent(db, lease["id"]) or 0.0
    if used >= lease["budget_usd"]:
        return (f"devulTest: lease {lease['id']}'s budget of ${lease['budget_usd']:.2f} is spent (${used:.2f}) - "
                "submit what you have, or stop")
    return None


def record(db: sqlite3.Connection, settings: Settings, lease: sqlite3.Row, provider: str, model: str | None,
           counts: dict) -> dict:
    """One answer's counts, priced and kept."""
    harness = harnesses.get(lease["harness"])
    if provider != harness.provider:
        raise Refused(f"lease {lease['id']} calls {harness.provider}, not {provider}")
    clean = {}
    for name in COUNTS:
        value = counts.get(name, 0)
        if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= LIMIT:
            raise Refused(f"'{name}' is a count of tokens")
        clean[name] = value
    asked = harness.canonical(model or "") or (model or "").strip().lower()
    own = harness.canonical(lease["model"]) or lease["model"].strip().lower()
    priced_as = asked if asked in settings.prices else own
    price = settings.prices.get(priced_as)
    cost = 0.0 if price is None else (clean["input"] * price.input + clean["cached"] * price.cached
                                      + clean["cache_write"] * price.cache_write + clean["output"] * price.output) / 1e6
    db.execute("""INSERT INTO usage (lease_id, at, provider, model, priced_as, input, cached, cache_write, output, cost_usd)
                  VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
               (lease["id"], store.now(), provider, (model or "")[:100] or None, priced_as if price else None,
                *(clean[n] for n in COUNTS), cost))
    return {"lease": lease["id"], "cost_usd": round(cost, 6), "spent_usd": round(spent(db, lease["id"]) or 0.0, 6),
            "priced_as": priced_as if price else None}
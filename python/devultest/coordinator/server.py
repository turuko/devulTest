"""The coordinator's one app: MCP at /mcp, and plain HTTP routes beside it, served by uvicorn."""
from __future__ import annotations

from collections.abc import Callable

from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from pydantic import AnyHttpUrl

from .. import __version__
from ..errors import Refused
from . import agents, events, harnesses, intake, issues, ledger, lessons, queries, runs, store, tools, webhooks, prs
from .settings import Settings

MAX_PUSH = 32 * 1024 * 1024

INSTRUCTIONS = ("devulTest's coordinator: a project's test runs, their baselines and diffs, the "
                "work they raise, and the fleet's shared context.")


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


def _need(params, name: str) -> str:
    value = params.get(name)
    if not value:
        raise queries.BadQuery(f"'{name}' is missing")
    return value


class Tokens:
    """MCP's token check: the coordinator's own tokens, their scopes as MCP scopes, the token's
    name as the client - so every note, lease and run is signed by who asked."""

    def __init__(self, settings: Settings):
        self.settings = settings

    async def verify_token(self, token: str) -> AccessToken | None:
        def look() -> tuple[str, list[str], int | None] | None:
            with store.connect(self.settings.database) as db:
                return store.token_info(db, token)
        found = await run_in_threadpool(look)
        if found is None:
            return None
        return AccessToken(token=token, client_id=found[0], scopes=found[1],
                           claims={"item": found[2]} if found[2] is not None else None)


def build(settings: Settings) -> MCPServer:
    server = MCPServer(name="devultest", version=__version__, instructions=INSTRUCTIONS,
                       token_verifier=Tokens(settings),
                       auth=AuthSettings(issuer_url=AnyHttpUrl(settings.url),
                                         resource_server_url=AnyHttpUrl(f"{settings.url}/mcp"),
                                         validate_token_resource=False))     # tokens are this server's own)     # tokens are this server's own
    tools.register(server, settings)

    async def answer(request: Request, ask: Callable) -> JSONResponse:
        """A read route: a live token with the read scope, then the query, in a worker thread."""
        token = _bearer(request)

        def work() -> dict:
            with store.connect(settings.database) as db:
                if not token or store.check_token(db, token, "read") is None:
                    raise intake.Denied("no valid read token")
                return ask(db)
        try:
            return JSONResponse(await run_in_threadpool(work))
        except intake.Denied as e:
            return JSONResponse({"error": str(e)}, status_code=401)
        except queries.BadQuery as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    # Custom routes bypass the SDK's authorization: /health is public by design, and every
    # other route checks its own token.
    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        def count() -> int:
            with store.connect(settings.database) as db:
                return db.execute("SELECT count(*) FROM runs").fetchone()[0]
        try:
            runs = await run_in_threadpool(count)
        except Exception as e:
            return JSONResponse({"status": "database unavailable", "error": str(e),
                                 "version": __version__}, status_code=503)
        return JSONResponse({"status": "ok", "version": __version__, "runs": runs})

    @server.custom_route("/ingest", methods=["POST"])
    async def ingest(request: Request) -> JSONResponse:
        token = _bearer(request)
        body = await request.body()
        if len(body) > MAX_PUSH:
            return JSONResponse({"error": "the push is larger than 32 MB"}, status_code=413)
        try:
            return JSONResponse(await run_in_threadpool(intake.receive, settings, token, body))
        except intake.Denied as e:
            return JSONResponse({"error": str(e)}, status_code=401)
        except intake.Conflict as e:
            return JSONResponse({"error": str(e)}, status_code=409)
        except intake.Invalid as e:
            return JSONResponse({"error": str(e)}, status_code=400)

    @server.custom_route("/lease/ended", methods=["POST"])
    async def lease_ended(request: Request) -> JSONResponse:
        """An agent's last word (134): wakes the dispatcher to close its lease now. It carries no
        data - the dispatcher checks the unit itself - and any live token with read may ring it."""
        token = _bearer(request)

        def known() -> bool:
            with store.connect(settings.database) as db:
                return store.check_token(db, token, "read") is not None
        if not token or not await run_in_threadpool(known):
            return JSONResponse({"error": "a token with the read scope is needed"}, status_code=401)
        events.BUS.post("lease")
        return JSONResponse({"status": "noted"}, status_code=202)

    @server.custom_route("/lease/model", methods=["POST"])
    async def lease_model(request: Request) -> JSONResponse:
        """The model proxy's question (155, 211): is this a live lease's token, whose API may it call,
        how does it pay - and is its budget spent? Answered from the lease itself - the agent cannot
        choose another credential or provider."""
        token = _bearer(request)

        def look() -> tuple[dict | None, str | None]:
            with store.connect(settings.database) as db:
                row = ledger.live(db, token)
                if row is None:
                    return None, None
                return ({"lease": row["id"], "auth": row["auth"], "provider": harnesses.get(row["harness"]).provider},
                        ledger.over(db, row))
        found, over = await run_in_threadpool(look) if token else (None, None)
        if found is None:
            return JSONResponse({"error": "not the token of a live lease"}, status_code=401)
        if over:
            return JSONResponse({**found, "error": over}, status_code=402)
        return JSONResponse(found)

    @server.custom_route("/lease/usage", methods=["POST"])
    async def lease_usage(request: Request) -> JSONResponse:
        """The model proxy's report (211): one answer's token counts for a live lease, priced and kept."""
        token = _bearer(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "a JSON body is needed"}, status_code=400)

        def keep() -> dict | None:
            with store.connect(settings.database) as db:
                row = ledger.live(db, token)
                if row is None:
                    return None
                return ledger.record(db, settings, row, str(body.get("provider")), body.get("model"),
                                     body.get("counts") or {})
        if not token or not isinstance(body, dict):
            return JSONResponse({"error": "not the token of a live lease"}, status_code=401)
        try:
            kept = await run_in_threadpool(keep)
        except Refused as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        if kept is None:
            return JSONResponse({"error": "not the token of a live lease"}, status_code=401)
        return JSONResponse(kept)

    @server.custom_route("/api/situation", methods=["GET"])
    async def situation(request: Request) -> JSONResponse:
        q = request.query_params
        return await answer(request, lambda db: queries.situation(
            db, _need(q, "project"), queries.since_time(q.get("since"))))

    @server.custom_route("/api/history", methods=["GET"])
    async def history(request: Request) -> JSONResponse:
        q = request.query_params
        given = q.getlist("param")
        return await answer(request, lambda db: queries.history(
            db, _need(q, "project"), _need(q, "key"),
            params=queries.parse_params(given) if given else None,
            machine=q.get("machine"), branch=q.get("branch"), source=q.get("source"),
            dirty=q.get("dirty") == "1", limit=queries.whole(q.get("limit"), 50)))

    return server


def transport_security(settings: Settings) -> TransportSecuritySettings:
    """Bound to localhost, the SDK accepts only localhost Host headers - protection against DNS
    rebinding. Requests through `tailscale serve` carry the tailnet name, so it is added here."""
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    for name in settings.names:
        hosts += [name, f"{name}:*"]
        origins.append(f"https://{name}")
    return TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=origins)


def serve(settings: Settings) -> None:
    import uvicorn
    
    events.Watcher(settings.database).start()
    runs.Worker(settings).start()
    if settings.github is not None and settings.github.webhook_secret_file is not None:
        webhooks.Listener(settings).start()
    if settings.github is not None:
        lessons.Filer(settings).start()
        issues.Syncer(settings).start()
        prs.Builder(settings).start()
    if settings.profiles:
        agents.Dispatcher(settings).start()
    
    app = build(settings).streamable_http_app(host=settings.host,
                                              transport_security=transport_security(settings))
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
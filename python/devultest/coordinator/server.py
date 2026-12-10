"""The coordinator's one app: MCP at /mcp, and plain HTTP routes beside it, served by uvicorn."""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import __version__
from . import intake, store
from .settings import Settings

MAX_PUSH = 32 * 1024 * 1024

INSTRUCTIONS = ("devulTest's coordinator: a project's test runs, their baselines and diffs, the "
                "work they raise, and the fleet's shared context.")


def build(settings: Settings) -> MCPServer:
    server = MCPServer(name="devultest", version=__version__, instructions=INSTRUCTIONS)

    # Custom routes bypass the SDK's authorization: /health is public by design, and every
    # later route checks its own token.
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
        auth = request.headers.get("authorization", "")
        token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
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

    app = build(settings).streamable_http_app(host=settings.host,
                                              transport_security=transport_security(settings))
    uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")
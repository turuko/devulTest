"""The coordinator's one app: MCP at /mcp, and plain HTTP routes beside it, served by uvicorn."""
from __future__ import annotations

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from .. import __version__
from .settings import Settings

INSTRUCTIONS = ("devulTest's coordinator: a project's test runs, their baselines and diffs, the "
                "work they raise, and the fleet's shared context.")


def build(settings: Settings) -> MCPServer:
    server = MCPServer(name="devultest", version=__version__, instructions=INSTRUCTIONS)

    # Custom routes bypass the SDK's authorization: /health is public by design, and every
    # later route checks its own token.
    @server.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> JSONResponse:
        return JSONResponse({"status": "ok", "version": __version__,
                             "database": str(settings.database)})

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
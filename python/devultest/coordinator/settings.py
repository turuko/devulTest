"""The coordinator's own config file: where it listens, the names it answers to, where its
database is. Strict, as devultest.toml is - an unknown key is an error."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from ..config import _read_toml, _Table
from ..errors import SetupError

DEFAULT_PATH = Path("/etc/devultest/coordinator.toml")


@dataclass(frozen=True)
class Settings:
    path: Path
    host: str
    port: int
    names: tuple[str, ...]        # the names clients use to reach it, e.g. vps.tailnet.ts.net
    database: Path


def load(path: Path = DEFAULT_PATH) -> Settings:
    top = _Table(_read_toml(path), str(path))

    server = _Table(top.table("server"), "[server]")
    host = server.string("host", "127.0.0.1")
    port = server.whole("port", 8765)
    names = server.strings("names", ())
    server.done()
    if not 0 < port < 65536:
        raise SetupError(f"{path}: [server] port {port} is not a port")

    store = _Table(top.table("database"), "[database]")
    database = Path(store.string("path"))
    store.done()

    top.done()
    return Settings(path, host, port, names, database)
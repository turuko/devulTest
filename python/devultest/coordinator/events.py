"""The coordinator's events (4b step 3c, decision 134): its threads wait for something to happen
instead of sleeping on a timer. Topics: "db" - anything committed to the database, by any thread
or process (a push, a result, a verdict, `fleet`); "lease" - an agent said it has ended; "github" -
a webhook rang for an issue; "lessons" - a webhook rang for a lesson's issue."""
from __future__ import annotations

import sqlite3
import threading
import time
import traceback
from pathlib import Path


class Waiter:
    """One thread's subscription: what has happened since it last looked."""

    def __init__(self, topics: tuple[str, ...]):
        self.topics = topics
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._pending: list[tuple[str, object]] = []

    def wait(self, timeout: float) -> list[tuple[str, object]]:
        """Blocks until an event on its topics, or the timeout; returns what came, [] on a timeout."""
        self._event.wait(timeout)
        with self._lock:
            came, self._pending = self._pending, []
            self._event.clear()
        return came

    def _post(self, topic: str, payload: object) -> None:
        with self._lock:
            self._pending.append((topic, payload))
            self._event.set()


class Bus:
    def __init__(self):
        self._lock = threading.Lock()
        self._waiters: list[Waiter] = []

    def subscribe(self, *topics: str) -> Waiter:
        waiter = Waiter(topics)
        with self._lock:
            self._waiters.append(waiter)
        return waiter

    def post(self, topic: str, payload: object = None) -> None:
        with self._lock:
            waiters = [w for w in self._waiters if topic in w.topics]
        for waiter in waiters:
            waiter._post(topic, payload)


BUS = Bus()


class Watcher(threading.Thread):
    """Says "db" whenever another connection has committed - SQLite's data_version changes then.
    It reads one counter from shared memory a second, never the tables: it is how a change made by
    any thread, or by `fleet` in another process, wakes the dispatcher and the GitHub sync at once."""

    EVERY = 1.0

    def __init__(self, database: Path, bus: Bus = BUS):
        super().__init__(name="devultest-events", daemon=True)
        self.database, self.bus = database, bus

    def run(self) -> None:
        last = None
        while True:
            try:
                db = sqlite3.connect(self.database, timeout=30, isolation_level=None)
                try:
                    while True:
                        version = db.execute("PRAGMA data_version").fetchone()[0]
                        if last is not None and version != last:
                            self.bus.post("db")
                        last = version
                        time.sleep(self.EVERY)
                finally:
                    db.close()
            except Exception:
                traceback.print_exc()
                last = None
                time.sleep(5)
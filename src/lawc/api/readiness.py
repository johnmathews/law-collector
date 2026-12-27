"""Whether the API can do its work: what `GET /readyz` answers (docs/api.md §2).

The page has to answer while the database hangs. On a disk that stopped answering, a
query neither ends nor reacts to being cancelled, and a timeout around it does not help:
the driver first tries to cancel the query and waits for that (measured: 12 seconds for a
2-second timeout), then closes the connection, whose server process stays behind. So:

- The check runs in a thread of its own, and the page waits for it at most `LIMIT`
  seconds. Nothing cancels it. It is a daemon thread, so it cannot hold up a shutdown.
- One check at a time, on one connection that stays open. While a check hangs, no other
  starts, so an outage costs one thread and one connection however long it lasts. The
  pool that `/v1` uses is never touched.
- When the database answers again, the stuck query ends, and the next request starts a
  new check. An answer that took longer than `LIMIT` does not count.

Postgres can answer reads from memory while its disk hangs, so the check reads the newest
worker heartbeat, which is a write every 10 seconds.
"""

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass, field

import psycopg
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import URL

log = logging.getLogger(__name__)

LIMIT = 4.0
"""Seconds the page waits for a check: it answers within about 5 whatever happens."""
REUSE = 5.0
"""Seconds a finished check's result is used again."""
MAX_HEARTBEAT_AGE = 60
NO_ANSWER = f"the database did not answer within {LIMIT:g} seconds"
BROKE_OFF = "the check broke off"
NO_WORKER = "no worker has a heartbeat"
OLD_HEARTBEAT = f"the newest worker heartbeat is over {MAX_HEARTBEAT_AGE} seconds old"

_HEARTBEAT_AGE = (
    "SELECT extract(epoch FROM clock_timestamp() - max(last_heartbeat))::float8 "
    "FROM procrastinate_workers"
)

type Probe = Callable[[], str | None]
"""Returns what is wrong, or None; may raise, and may take for ever."""


def conninfo_of(url: URL) -> str:
    """The libpq connection string for an SQLAlchemy URL.

    Built from its parts, so that each is escaped. libpq refuses a URL with a space in the
    password, and its message, which goes to the log, repeats the password.
    """
    return make_conninfo(
        host=url.host,
        port=url.port,
        user=url.username,
        password=url.password,
        dbname=url.database,
        **{name: value for name, value in url.query.items() if isinstance(value, str)},
    )


class DatabaseProbe:
    """Asks Postgres for the newest worker heartbeat, on a connection it keeps open."""

    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo
        self.connection: psycopg.Connection | None = None

    def __call__(self) -> str | None:
        age = self._heartbeat_age()
        if age is None:
            return NO_WORKER
        return OLD_HEARTBEAT if age > MAX_HEARTBEAT_AGE else None

    def _heartbeat_age(self) -> float | None:
        if self.connection is not None:
            try:
                return self._ask(self.connection)
            except psycopg.OperationalError:
                if not self.connection.closed:
                    raise
                self.connection = None  # Postgres restarted: connect again, once
        self.connection = self._connect()
        return self._ask(self.connection)

    def _connect(self) -> psycopg.Connection:
        return psycopg.connect(
            self._conninfo,
            application_name="lawc-readyz",
            # Never idle in a transaction, which would hold back vacuum.
            autocommit=True,
            # A server that is gone is noticed in about 25 seconds, or 10 when a query was
            # sent. One that waits for its disk still acknowledges, so its query stays.
            keepalives=1,
            keepalives_idle=10,
            keepalives_interval=5,
            keepalives_count=3,
            tcp_user_timeout=10_000,
            # Giving up on a hanging login leaves its server process behind, so do that
            # rarely: the driver's default, 130 seconds, would add one every two minutes.
            connect_timeout=3600,
        )

    @staticmethod
    def _ask(connection: psycopg.Connection) -> float | None:
        row = connection.execute(_HEARTBEAT_AGE).fetchone()
        return None if row is None else row[0]

    def close(self) -> None:
        if self.connection is not None:
            self.connection.close()
            self.connection = None


@dataclass
class _Check:
    """One run of the probe. `done` ends when the probe does, if ever."""

    started: float
    finished: float | None = None
    problem: str | None = None
    done: Future[None] = field(default_factory=Future)

    def answered_within(self, limit: float) -> bool:
        return self.finished is not None and self.finished - self.started <= limit


class Readiness:
    """Runs `probe`, one at a time, and says what is wrong within `limit` seconds."""

    def __init__(self, probe: Probe, *, limit: float = LIMIT, reuse: float = REUSE) -> None:
        self._probe = probe
        self._limit = limit
        self._reuse = reuse
        self._lock = threading.Lock()
        self._check: _Check | None = None
        self._said: str | None = None

    async def problem(self) -> str | None:
        """None when ready, else the reason, for the log and not for the caller."""
        check = self._current()
        left = check.started + self._limit - time.monotonic()
        if check.finished is None and left > 0:
            # `wait` leaves the check alone when the time is up; `wait_for` would cancel it.
            await asyncio.wait({asyncio.wrap_future(check.done)}, timeout=left)
        problem = check.problem if check.finished is not None else NO_ANSWER
        self._say(problem)
        return problem

    def close(self) -> None:
        """Close the probe's connection, unless a check is using it: exiting does then."""
        with self._lock:
            busy = self._check is not None and self._check.finished is None
        if not busy and isinstance(self._probe, DatabaseProbe):
            self._probe.close()

    def _current(self) -> _Check:
        """The check that is running, the last one while its answer is fresh, or a new one."""
        with self._lock:
            check, now = self._check, time.monotonic()
            if check is not None and (
                check.finished is None
                or (check.answered_within(self._limit) and now - check.finished < self._reuse)
            ):
                return check
            check = _Check(started=now)
            threading.Thread(target=self._run, args=(check,), name="readyz", daemon=True).start()
            self._check = check
            return check

    def _run(self, check: _Check) -> None:
        problem: str | None = BROKE_OFF
        try:
            problem = self._probe()
        except Exception as error:  # whatever it is, the API is not ready
            problem = f"{type(error).__name__}: {error}"
        finally:  # also when the thread ends another way, or no other check would start
            check.problem = problem
            check.finished = time.monotonic()
            check.done.set_result(None)

    def _say(self, problem: str | None) -> None:
        with self._lock:
            if problem == self._said:
                return
            self._said = problem
        if problem is None:
            log.info("ready again")
        else:
            log.warning("not ready: %s", problem)

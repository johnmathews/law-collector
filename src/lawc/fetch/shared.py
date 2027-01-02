"""The pace that every process shares, in Postgres (ADR-0020, docs/fetch-layer.md §3).

One row of `fetch_host` per host. Before each request a process takes the host's turn with
one UPDATE, which succeeds only when the host is open, no pause runs, and the gap since the
last request of any process is over. Postgres's clock decides. Otherwise the process sleeps
and asks again, so a new rate, a pause and a closed host reach it within seconds.

After each request it counts the answer, and `lawc.fetch.rules` decides what a sign of
trouble does. Without the database no request goes out.
"""

import asyncio
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from sqlalchemy import bindparam, func, select, text
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from lawc.db.models.fetch import (
    FetchHost,
    FetchHostEvent,
    FetchHostEventKind,
    FetchIssue,
    FetchSlot,
)
from lawc.db.session import create_session_factory
from lawc.fetch import rules
from lawc.fetch.clock import Clock, SystemClock
from lawc.fetch.errors import HostClosedError, PaceUnavailableError
from lawc.fetch.pace import SHORT_PATIENCE, Answer, Patience, Turn, Waits
from lawc.fetch.policy import HostPolicy
from lawc.fetch.result import FetchOutcome

logger = logging.getLogger("lawc.fetch")

LOOK_AGAIN_SECONDS: Final = 5.0
"""A waiting process looks at the row this often: the longest a change takes to reach it."""
DATABASE_TRY_SECONDS: Final = 10.0
DATABASE_AWAY_SECONDS: Final = 600.0
DATABASE_LONGEST_SLEEP: Final = 30.0
REFUSAL_RETRY_SECONDS: Final = 1.0
"""A refusal that waits for the database is tried this often: until it is recorded, the
others can ask."""
AFTER_OUTAGE_SECONDS = 25.0
"""How long a caller that saw the database away still asks nothing once it is back. A refusal
that another process met meanwhile is recorded first: its last try can hang for
`DATABASE_TRY_SECONDS` and ten more, in which psycopg tries to cancel it, and the next comes
`REFUSAL_RETRY_SECONDS` later."""
AFTER_AN_ERROR_SECONDS: Final = 3.0
"""The same after an error that Postgres answered with, such as a full disk: no try hangs then,
so the refusal of another process follows within a second or two."""
_NOT_THERE: Final = ("08", "57P01", "57P02", "57P03", "53300")
"""How the SQLSTATE of an outage starts: a broken connection, a server that stops or starts,
or that takes no more connections."""
LATE_TURNS: Final = 3
"""How many turns in a row are given up for being late. When every commit is slow, the row it
holds keeps the requests apart."""
LAST_WORDS_SECONDS: Final = 10.0
"""How long a cancelled run still tries to record a refusal."""
TEXT_LIMIT: Final = 2000
FIRST_BYTE_BUCKETS: Final = (0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0, 60.0)

# `ahead` is 0 except in tests, which skip the waits.
_MOMENT = """
WITH moment AS MATERIALIZED (
    SELECT clock_timestamp() + make_interval(secs => CAST(:ahead AS double precision)) AS now
)"""
# The same rule as `rules.rate_in_force`. A test compares the two.
_SET_OR_START = (
    "CASE WHEN rate_per_minute BETWEEN 1 AND CAST(:ceiling AS bigint) THEN rate_per_minute "
    "ELSE CAST(:start AS bigint) END"
)
_RATE = (
    f"CASE WHEN slow_until > moment.now THEN "
    f"greatest(1, ({_SET_OR_START}) * coalesce(slow_percent, {rules.HALF}) / 100) "
    f"ELSE {_SET_OR_START} END"
)
_NEXT = f"last_at + make_interval(secs => 60.0 / ({_RATE}))"
# A `last_at` in the future means that the server's clock was set back: nobody waits for it.
# The row is locked before the clock is read: a turn that waited for the lock counts from when
# it is given, or the next one would follow at once.
_TAKE = text(f"""
WITH locked AS MATERIALIZED (SELECT host FROM fetch_host WHERE host = :host FOR UPDATE),
moment AS MATERIALIZED (
    SELECT clock_timestamp() + make_interval(secs => CAST(:ahead AS double precision)) AS now,
        extract(epoch FROM clock_timestamp() - statement_timestamp()) AS waited
    FROM locked
)
UPDATE fetch_host SET last_at = moment.now FROM moment
WHERE host = :host
  AND closed_at IS NULL
  AND (paused_until IS NULL OR paused_until <= moment.now)
  AND (last_at IS NULL OR {_NEXT} <= moment.now OR last_at > moment.now + interval '5 seconds')
RETURNING {_RATE} AS rate, rate_per_minute AS stored,
    CAST(moment.waited AS double precision) AS waited""")  # noqa: S608 - fixed text
_LOOK = text(f"""{_MOMENT}
SELECT moment.now AS now, closed_at, closed_by, closed_reason, paused_until, pause_reason,
    CAST(extract(epoch FROM {_NEXT} - moment.now) AS double precision) AS turn_in
FROM fetch_host, moment
WHERE host = :host""")  # noqa: S608 - fixed text
_COUNT = text(f"""{_MOMENT}
INSERT INTO fetch_slot AS slot (host, started_at, rate_per_minute, requests, statuses,
    server_errors, no_answer, refusals, pauses, first_byte)
SELECT :host, date_bin('5 minutes', moment.now, TIMESTAMPTZ '2000-01-01 00:00+00'), :rate, 1,
    :statuses, :server_errors, :no_answer, :refusals, :pauses, :first_byte
FROM moment
ON CONFLICT (host, started_at, rate_per_minute) DO UPDATE SET
    requests = slot.requests + 1,
    statuses = slot.statuses || (
        SELECT coalesce(jsonb_object_agg(key, 1 + coalesce((slot.statuses ->> key)::bigint, 0)),
            '{{}}'::jsonb)
        FROM jsonb_object_keys(excluded.statuses) AS key),
    server_errors = slot.server_errors + excluded.server_errors,
    no_answer = slot.no_answer + excluded.no_answer,
    refusals = slot.refusals + excluded.refusals,
    pauses = slot.pauses + excluded.pauses,
    first_byte = slot.first_byte || (
        SELECT coalesce(jsonb_object_agg(key, 1 + coalesce((slot.first_byte ->> key)::bigint, 0)),
            '{{}}'::jsonb)
        FROM jsonb_object_keys(excluded.first_byte) AS key)
RETURNING (SELECT now FROM moment) AS now, (xmax = 0) AS new""").bindparams(  # noqa: S608 - fixed text
    bindparam("statuses", type_=JSONB), bindparam("first_byte", type_=JSONB)
)

_PROBLEMS = frozenset({FetchOutcome.ERROR, FetchOutcome.THROTTLED, FetchOutcome.BLOCKED})
_LOUD = frozenset(
    {FetchHostEventKind.CLOSED, FetchHostEventKind.TRIAL_ENDED, FetchHostEventKind.SLOWED}
)


@dataclass(frozen=True, slots=True)
class _Asked:
    """The answer of the row: a turn at `rate`, or why there is none now."""

    rate: int | None = None
    stored: int | None = None
    taken: float = 0.0  # when, on this process's clock
    wait: float = 0.0
    now: datetime | None = None
    paused_until: datetime | None = None
    pause_reason: str = ""
    closed: str | None = None


@dataclass(slots=True)
class _Lane:
    """One process's requests to one host: its places in flight, and the queue for a turn."""

    places: asyncio.Semaphore
    queue: asyncio.Lock = field(default_factory=asyncio.Lock)


class SharedPace:
    """A `Pace` whose state is in Postgres. One object serves one run, command or session.

    - `who` names the caller in the record ("run 52"), and `run_id` its run.
    - `picks_addresses=True` is for the repair agent, which can ask for addresses no run
      would. A refusal then ends its session and closes the host for nobody else, and its server
      errors are recorded but slow nobody down. A bot check closes the host for everyone, as
      always, and a 429 or a Retry-After counts for everyone too.
    - `before_turn` is asked before each turn, with the host. It raises a FetchStoppedError
      when the caller may not go on. A database error in it is waited out as any other."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        who: str,
        run_id: int | None = None,
        patience: Patience = SHORT_PATIENCE,
        picks_addresses: bool = False,
        before_turn: Callable[[str], Awaitable[None]] | None = None,
        clock: Clock | None = None,
        ahead: Callable[[], float] = lambda: 0.0,
    ) -> None:
        self._sessions = sessions
        self._who = who
        self._run_id = run_id
        self._waits = Waits(patience)
        self._picks_addresses = picks_addresses
        self._before_turn = before_turn
        self._clock = clock or SystemClock()
        self._ahead = ahead
        self._lanes: dict[str, _Lane] = {}
        self._closed: dict[str, str] = {}
        self._charged: dict[str, datetime] = {}
        self._warned: defaultdict[str, set[int]] = defaultdict(set)
        self._late: defaultdict[str, int] = defaultdict(int)  # late turns in a row, by host
        self._rest_due = 0.0  # what the failed tries since the last good one ask for
        self._rest_until: float | None = None

    @asynccontextmanager
    async def slot(self, host: str, policy: HostPolicy) -> AsyncIterator[Turn]:
        lane = self._lanes.get(host)
        if lane is None:
            lane = self._lanes[host] = _Lane(asyncio.Semaphore(policy.max_concurrency))
        async with lane.places:
            async with lane.queue:
                rate = await self._turn(host, policy)
            yield Turn(rate=rate)

    async def _turn(self, host: str, policy: HostPolicy) -> int:
        while True:
            self._stop_if_closed(host)
            asked = await self._patiently(host, lambda session: self._ask(session, host, policy))
            self._stop_if_closed(host)  # another request of this process may have met a refusal
            if asked.closed is not None:
                raise HostClosedError(host, f"{host} is closed: {asked.closed}")
            if asked.rate is None:
                self._start_pause(host, asked)
                await self._clock.sleep(min(max(asked.wait, 0.005), LOOK_AGAIN_SECONDS))
            elif (rest := self._rest_after_outage()) > 0:
                await self._clock.sleep(rest)
            elif not self._is_late(host, asked.rate, asked.taken):
                self._warn_of_a_wrong_rate(host, policy, asked.stored)
                return asked.rate

    def _stop_if_closed(self, host: str) -> None:
        if host in self._closed:
            raise HostClosedError(host, f"{host} is closed: {self._closed[host]}")

    def _is_late(self, host: str, rate: int, taken: float) -> bool:
        """Whether a turn arrived when the next one may be another process's already."""
        if self._clock.monotonic() - taken <= 60 / rate:
            self._late[host] = 0
            return False
        self._late[host] += 1
        return self._late[host] <= LATE_TURNS

    def _rest_after_outage(self) -> float:
        return 0.0 if self._rest_until is None else self._rest_until - self._clock.monotonic()

    async def _ask(self, session: AsyncSession, host: str, policy: HostPolicy) -> _Asked:
        if self._before_turn is not None:
            await self._before_turn(host)
        values = {
            "host": host,
            "ahead": self._ahead(),
            "start": policy.start_per_minute,
            "ceiling": policy.ceiling,
        }
        await session.connection()  # so that making one does not count as lateness
        started = self._clock.monotonic()
        if (turn := (await session.execute(_TAKE, values)).one_or_none()) is not None:
            # The turn counts from when it had the row, however late the answer arrives.
            return _Asked(rate=turn.rate, stored=turn.stored, taken=started + turn.waited)
        row = (await session.execute(_LOOK, values)).one_or_none()
        if row is None:
            await add_host(session, host)
            return await self._ask(session, host, policy)
        if row.closed_at is not None:
            since = f"{row.closed_at:%Y-%m-%d %H:%M} UTC"
            return _Asked(closed=f"{row.closed_reason} (since {since}, {row.closed_by})")
        if row.paused_until is not None and row.paused_until > row.now:
            return _Asked(
                wait=(row.paused_until - row.now).total_seconds(),
                now=row.now,
                paused_until=row.paused_until,
                pause_reason=row.pause_reason or "",
            )
        return _Asked(wait=row.turn_in or 0.0)

    def _start_pause(self, host: str, asked: _Asked) -> None:
        """Take a pause from this caller's patience: once, and again only when it grows."""
        if asked.paused_until is None or asked.now is None:
            return
        charged = self._charged.get(host)
        if charged is not None and asked.paused_until <= charged:
            return
        start = asked.now if charged is None else max(asked.now, charged)
        cost = (asked.paused_until - start).total_seconds()
        self._waits.start(host, asked.wait, asked.pause_reason, cost=cost)
        self._charged[host] = asked.paused_until

    def _warn_of_a_wrong_rate(self, host: str, policy: HostPolicy, stored: int | None) -> None:
        if stored is None or 1 <= stored <= policy.ceiling or stored in self._warned[host]:
            return
        self._warned[host].add(stored)
        logger.warning(
            "the rate set for %s, %d a minute, is not between 1 and its ceiling of %d; "
            "using the start rate of %d",
            host,
            stored,
            policy.ceiling,
            policy.start_per_minute,
            extra={"host": host},
        )

    def refuses_wait(self, host: str, seconds: float) -> str | None:
        return self._waits.refusal(host, seconds)

    async def answered(self, host: str, policy: HostPolicy, turn: Turn, answer: Answer) -> None:
        if not answer.refused:

            async def record(session: AsyncSession) -> None:
                await self._record(session, host, policy, turn, answer)

            if answer.asks_to_wait:
                await self._to_the_end(host, answer, record)
            else:
                await self._patiently(host, record)
            return
        # First what needs no database: this caller asks no more, and the log says why.
        reason = self._closed[host] = clean(answer.reason)
        everyone = self._closes_for_everyone(answer)
        logger.error(
            "%s refused a request (%s); closing it for %s",
            host,
            reason,
            "every process" if everyone else "this session",
            extra={"host": host},
        )
        # Then the record, however long it takes. Until then the others can go on asking.
        stored = asyncio.Event()
        recording = asyncio.create_task(
            self._by_every_way(host, lambda s: self._record(s, host, policy, turn, answer), stored)
        )
        caller = asyncio.current_task()
        try:
            if caller is not None and caller.cancelling():
                raise asyncio.CancelledError
            await asyncio.shield(recording)
        except asyncio.CancelledError:
            # The run is being stopped. The other processes must still hear of the refusal.
            heard = asyncio.create_task(stored.wait())
            try:
                await asyncio.wait(
                    {recording, heard},
                    timeout=LAST_WORDS_SECONDS,
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:  # also when it is stopped a second time
                heard.cancel()
                recording.cancel()  # when it is stored, only a dead connection is left to end
                if not stored.is_set():
                    _say_not_recorded(host, reason, everyone=everyone)
            raise
        except Exception:  # a mistake in both ways, not an outage: another try cannot help
            if not stored.is_set():
                _say_not_recorded(host, reason, everyone=everyone)
            raise

    async def _to_the_end(
        self, host: str, answer: Answer, record: Callable[[AsyncSession], Awaitable[None]]
    ) -> None:
        """Record what the host asks of every process, also when this one is being stopped."""
        hurry, caller = asyncio.Event(), asyncio.current_task()
        recording = asyncio.create_task(self._patiently(host, record, hurry=hurry))
        try:
            if caller is not None and caller.cancelling():
                raise asyncio.CancelledError
            await asyncio.shield(recording)
        except asyncio.CancelledError:
            hurry.set()
            try:
                await asyncio.wait({recording}, timeout=LAST_WORDS_SECONDS)
            finally:  # also when it is stopped a second time, or its record is stopped too
                stored = (
                    recording.done() and not recording.cancelled() and recording.exception() is None
                )
                recording.cancel()
                if not stored:
                    logger.error(
                        "could not record that %s asked to wait (%s); the other processes go "
                        "on at their rate",
                        host,
                        clean(answer.reason),
                        extra={"host": host},
                    )
            raise

    async def _record(
        self, session: AsyncSession, host: str, policy: HostPolicy, turn: Turn, answer: Answer
    ) -> None:
        """Count the answer, and do what the rules say about it. The slot is always changed
        before the host's row, so two processes cannot wait for each other.

        A server error that says when to come back is a pause and no strain: the host is waited
        for, and keeps its rate (docs/fetch-layer.md §3.2)."""
        paused = answer.retry_after is not None and answer.retry_after > 0
        strain = answer.strain and not paused and not self._picks_addresses
        counted = (
            await session.execute(
                _COUNT,
                {
                    "host": host,
                    "ahead": self._ahead(),
                    "rate": turn.rate,
                    "statuses": {} if answer.status is None else {str(answer.status): 1},
                    "server_errors": int(strain and answer.status is not None),
                    "no_answer": int(strain and answer.status is None),
                    "refusals": int(answer.refused),
                    "pauses": int(paused),
                    "first_byte": {}
                    if answer.first_byte is None
                    else {first_byte_bucket(answer.first_byte): 1},
                },
            )
        ).one()
        now, why = counted.now, clean(answer.reason)
        if answer.outcome in _PROBLEMS:
            session.add(
                FetchIssue(
                    host=host,
                    at=now,
                    run_id=self._run_id,
                    url=clean(answer.url),
                    status=answer.status,
                    outcome=answer.outcome,
                    rate_per_minute=turn.rate,
                    detail=why,
                )
            )
        closes = answer.refused and self._closes_for_everyone(answer)
        asked_for_less = answer.status == 429
        sign = why if asked_for_less else None
        if sign is None and strain:
            sign = await _strain(session, host, now, why)
        if not (closes or paused or sign is not None or counted.new):
            return

        row = await locked_host(session, host)
        changes: list[rules.Change] = []
        if closes:
            changes += rules.close(row, policy, now, self._who, why)
        else:
            if answer.retry_after is not None and paused:
                changes += rules.pause(row, policy, now, answer.retry_after, why)
            if sign is not None:
                changes += rules.go_back(row, policy, now, sign, asked_for_less=asked_for_less)
            elif row.trial_since is not None:
                full = await full_slots(session, row, policy)
                changes += rules.hold(row, policy, full_slots=full)
        record_changes(session, host, now, self._who, changes)

    def _closes_for_everyone(self, refusal: Answer) -> bool:
        return refusal.bot_check or not self._picks_addresses

    async def _patiently[T](
        self,
        host: str,
        query: Callable[[AsyncSession], Awaitable[T]],
        *,
        give_up: bool = True,
        sessions: async_sessionmaker[AsyncSession] | None = None,
        hurry: asyncio.Event | None = None,
    ) -> T:
        """Run `query` in a transaction of its own; while Postgres is away, try again for up
        to ten minutes with growing waits, or without end and each second. A backup or an
        update of the database must not end a long run. Once `hurry` is set, it tries each
        second, and the wait it was in ends."""
        started, delay, quiet_until = self._clock.monotonic(), 1.0, 0.0
        sessions = sessions or self._sessions
        while True:
            try:
                async with asyncio.timeout(DATABASE_TRY_SECONDS):
                    async with sessions() as session, session.begin():
                        result = await query(session)
                if self._rest_due:
                    until = self._clock.monotonic() + self._rest_due
                    self._rest_due, self._rest_until = 0.0, max(until, self._rest_until or until)
                return result
            except (DBAPIError, PoolTimeoutError, TimeoutError) as error:
                if not _is_away(error):
                    raise
                self._rest_due = max(self._rest_due, _rest_after(error))
                away = self._clock.monotonic() - started
                if give_up and away >= DATABASE_AWAY_SECONDS:
                    msg = (
                        f"no request to {host} without its pace: the database stayed away for "
                        f"{away / 60:.0f} minutes ({type(error).__name__})"
                    )
                    raise PaceUnavailableError(host, msg) from error
                hurried = hurry is not None and hurry.is_set()
                pause = delay if give_up and not hurried else REFUSAL_RETRY_SECONDS
                if give_up or away >= quiet_until:  # each second would fill the log
                    logger.warning(
                        "the database is away (%s); no request to %s meanwhile, next try in %.0fs",
                        type(error).__name__,
                        host,
                        pause,
                        extra={"host": host},
                    )
                    quiet_until = away + delay
                    delay = min(2 * delay, DATABASE_LONGEST_SLEEP)
            if hurry is None or hurried:
                await self._clock.sleep(pause)
            else:
                await self._sleep_until(hurry, pause)

    async def _sleep_until(self, event: asyncio.Event, seconds: float) -> None:
        """Sleep, but no longer than until `event` is set."""
        either = {
            asyncio.create_task(self._clock.sleep(seconds)),
            asyncio.create_task(event.wait()),
        }
        try:
            await asyncio.wait(either, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in either:
                task.cancel()

    async def _by_every_way(
        self,
        host: str,
        query: Callable[[AsyncSession], Awaitable[None]],
        succeeded: asyncio.Event,
    ) -> None:
        """Run `query` until it has succeeded once, however long that takes.

        First on a connection of the pool. When that takes more than a moment or fails, on
        new connections too: after a network fault every connection in the pool can be dead
        without a sign, and at Postgres's connection limit only the pool still works. The
        first to succeed ends the other, and the rows it changes keep the two apart.
        Both can still succeed where two five-minute slots meet, or when the answer to a
        commit is lost: the refusal is then counted twice, and the host closes once."""
        tries = {asyncio.create_task(self._patiently(host, query, give_up=False))}
        failed: BaseException | None = None
        try:
            finished, _ = await asyncio.wait(tries, timeout=REFUSAL_RETRY_SECONDS)
            if not any(task.exception() is None for task in finished):
                new = self._patiently(host, query, give_up=False, sessions=self._outside_the_pool())
                tries.add(asyncio.create_task(new))
            waiting = set(tries)
            while waiting:
                finished, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                for task in finished:
                    if (failed := task.exception()) is None:
                        succeeded.set()
                        return
                    logger.error("%s: a try to record a refusal failed", host, exc_info=failed)
        finally:
            for task in tries:
                task.cancel()
            await asyncio.gather(*tries, return_exceptions=True)
        if failed is not None:
            raise failed

    def _outside_the_pool(self) -> async_sessionmaker[AsyncSession]:
        """Sessions with a new connection each."""
        engine = getattr(self._sessions, "kw", {}).get("bind")
        if not isinstance(engine, AsyncEngine):
            return self._sessions
        return create_session_factory(create_async_engine(engine.url, poolclass=NullPool))


def _is_away(error: Exception) -> bool:
    if isinstance(error, DBAPIError):
        return isinstance(error, OperationalError | InterfaceError) or error.connection_invalidated
    return True


def _say_not_recorded(host: str, reason: str, *, everyone: bool) -> None:
    """The operator copies the command: none of the portal's text in or before it."""
    logger.error(
        "could not record that %s refused a request%s (%s)",
        host,
        f"; run `lawc rates close {host} --by WHO --why 'refused a request'` "
        "once the database is back"
        if everyone
        else "",
        reason,
        extra={"host": host},
    )


def is_answer(error: Exception) -> bool:
    """Whether Postgres is there and answered with this error. A try without an answer is
    taken for an outage: a lock wait looks the same."""
    code = getattr(error.orig, "sqlstate", None) if isinstance(error, DBAPIError) else None
    return code is not None and not str(code).startswith(_NOT_THERE)


def _rest_after(error: Exception) -> float:
    return AFTER_AN_ERROR_SECONDS if is_answer(error) else AFTER_OUTAGE_SECONDS


async def _strain(session: AsyncSession, host: str, now: datetime, why: str) -> str | None:
    """The sign of strain in this slot and the one before it, or None."""
    requests, errors = (
        await session.execute(
            select(
                func.coalesce(func.sum(FetchSlot.requests), 0),
                func.coalesce(func.sum(FetchSlot.server_errors + FetchSlot.no_answer), 0),
            ).where(FetchSlot.host == host, FetchSlot.started_at > now - 2 * rules.SLOT)
        )
    ).one()
    if not rules.is_strain(requests=int(requests), errors=int(errors)):
        return None
    return (
        f"{errors} of the last {requests} requests got a server error or no answer; "
        f"the last one: {why}"
    )


async def full_slots(session: AsyncSession, row: FetchHost, policy: HostPolicy) -> int:
    """The slots of the running trial that count: collected at its rate, and busy enough."""
    if row.trial_since is None:
        return 0
    rate = rules.set_or_start_rate(row, policy)
    counted = await session.scalar(
        select(func.count())
        .select_from(FetchSlot)
        .where(
            FetchSlot.host == row.host,
            FetchSlot.started_at >= row.trial_since,
            FetchSlot.rate_per_minute == rate,
            FetchSlot.requests >= rules.full_slot_requests(rate),
        )
    )
    return counted or 0


async def add_host(session: AsyncSession, host: str) -> None:
    await session.execute(insert(FetchHost).values(host=host).on_conflict_do_nothing())


async def locked_host(session: AsyncSession, host: str) -> FetchHost:
    """The row of `host`, locked until the transaction ends; made when it is missing."""
    await add_host(session, host)
    return await session.get_one(FetchHost, host, with_for_update=True, populate_existing=True)


def record_changes(
    session: AsyncSession, host: str, now: datetime, who: str, changes: list[rules.Change]
) -> None:
    for change in changes:
        session.add(
            FetchHostEvent(
                host=host,
                at=now,
                kind=change.kind,
                old_rate=change.old_rate,
                new_rate=change.new_rate,
                who=who,
                why=change.why,
            )
        )
        logger.log(
            logging.WARNING if change.kind in _LOUD else logging.INFO,
            "%s: %s, %d to %d a minute (%s)",
            host,
            change.kind.value,
            change.old_rate,
            change.new_rate,
            change.why,
            extra={"host": host},
        )


def first_byte_bucket(seconds: float) -> str:
    """The bucket of a time to the first byte: the smallest bound that holds it."""
    return next((f"{bound:g}" for bound in FIRST_BYTE_BUCKETS if seconds <= bound), "more")


def clean(value: str) -> str:
    """A portal's text, safe to store and to print: a space for every character that is not
    printable (NUL and half characters, which Postgres refuses, and escape codes, which
    could steer the terminal that shows it), and not endless."""
    plain = "".join(c if c.isprintable() else " " for c in value[:TEXT_LIMIT])
    return plain.strip() or "(no reason given)"

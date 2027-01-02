"""What Prometheus sees of Postgres, the job queue and the pace now, read by the worker.

The dashboard "law-collector: machine and worker" shows them beside what the machine's own
exporters say (docs/health.md §7.4). The worker reads them every 30 seconds, on a connection of
its pool, so they need no exporter for Postgres; while it is down they are absent.

Connections are those to our database, the only one on the server in production.
`lawc_db_transactions_total` and `lawc_db_blocks_total` count from when Postgres last reset its
statistics.

No label holds text from the database but the names of our own tables: a query can quote a
document, and a program can call itself anything (`program_of`).
"""

from collections.abc import Iterable, Iterator, Mapping
from datetime import UTC, datetime, timedelta

from prometheus_client import REGISTRY, CollectorRegistry
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models.fetch import FetchSlot
from lawc.digest.jobs import DIGEST_QUEUE
from lawc.runs.jobs import HEAL_QUEUE, QUEUE, TRIAGE_QUEUE
from lawc.runs.source_metrics import Metrics, Sample, SourceFigures
from lawc.topics.jobs import TOPICS_QUEUE
from lawc.webhooks.jobs import DISPATCH_QUEUE, WEBHOOK_QUEUE

SLOT = timedelta(minutes=5)
"""How long one `fetch_slot` lasts."""
BIGGEST = 8
"""So many parts of the database by name; the rest together is `REST`."""
REST = "everything else"
TIMEOUT_MS = 8_000
"""The database gives up a query after this, before the worker gives up the reading."""

API, WORKER, RUNS, OTHER = "api", "worker", "backfills and other runs", "other"
_PROGRAMS = {"lawc api": API, "lawc-readyz": API, "lawc worker": WORKER}

QUEUES = {
    QUEUE: "collecting",
    WEBHOOK_QUEUE: "webhooks",
    DISPATCH_QUEUE: "finding new webhooks",
    TRIAGE_QUEUE: "triage and upkeep",
    HEAL_QUEUE: "repair",
    DIGEST_QUEUE: "daily email",
    TOPICS_QUEUE: "topics",
}
"""What each queue is called on the dashboard. A test compares them with the worker's."""

READ_AT = "lawc_machine_read_timestamp_seconds"
READ: Metrics = {
    READ_AT: (
        "When the worker last read these figures from the database. 0 until its first reading.",
        (),
    ),
    "lawc_db_connections": (
        "Connections to the database now, by the program that opened them.",
        ("program",),
    ),
    "lawc_db_connections_max": ("The most connections Postgres accepts.", ()),
    "lawc_db_size_bytes": ("The size of the database.", ()),
    "lawc_db_part_bytes": (
        "The biggest tables, each without its indexes, and the indexes of a table together. What "
        "is not among the biggest 8 is in 'everything else'.",
        ("part",),
    ),
    "lawc_db_transactions_total": (
        "Transactions since Postgres last reset its statistics: committed or rolled back.",
        ("result",),
    ),
    "lawc_db_blocks_total": (
        "Blocks read since then: found in Postgres's own memory, or asked of the system.",
        ("source",),
    ),
    "lawc_db_longest_query_seconds": ("How long the oldest query that runs now has run.", ()),
    "lawc_db_waiting_for_lock": ("Connections that wait for a lock now.", ()),
    "lawc_jobs": (
        "Jobs now: running, due (they wait for a free place), or later (planned).",
        ("queue", "state"),
    ),
    "lawc_jobs_at_once": ("How many jobs of the queue can run at once.", ("queue",)),
    "lawc_jobs_longest_wait_seconds": (
        "How long the oldest due job has waited. 0 when none waits.",
        ("queue",),
    ),
    "lawc_jobs_day": (
        "Jobs that ended in the last 24 hours: finished, failed, or cut short by a worker that "
        "stopped.",
        ("queue", "result"),
    ),
    "lawc_jobs_day_seconds": (
        "How long the last try of those jobs took: half of them at most this long, and the "
        "longest. Absent when none ended.",
        ("queue", "figure"),
    ),
    "lawc_fetch_host_per_minute": (
        "Requests a minute to the portal, by every process, in the last whole five minutes.",
        ("portal",),
    ),
}


def machine_figures(registry: CollectorRegistry | None = REGISTRY) -> SourceFigures:
    return SourceFigures(registry, metrics=READ, read_at=READ_AT)


MACHINE = machine_figures()


def program_of(name: str | None) -> str:
    """The program a connection belongs to, from its application name (`lawc.cli` sets it)."""
    if name in _PROGRAMS:
        return _PROGRAMS[name]
    return RUNS if (name or "").startswith("lawc ") else OTHER


async def show_machine(
    sessions: async_sessionmaker[AsyncSession],
    hosts: Iterable[str],
    at_once: Mapping[str, int],
    figures: SourceFigures = MACHINE,
    now: datetime | None = None,
) -> None:
    """Read every figure, then show them together. `at_once` is each queue's concurrency."""
    now = now or datetime.now(UTC)
    async with sessions() as session:
        # For this transaction only (`true`): the connection goes back to a pool of runs.
        await session.execute(select(func.set_config("statement_timeout", str(TIMEOUT_MS), True)))
        samples = [
            *await _server(session),
            *await _parts(session),
            *await _jobs_now(session),
            *await _jobs_of_a_day(session),
            *await _requests(session, list(hosts), now),
        ]
    for queue, count in at_once.items():
        samples.append(("lawc_jobs_at_once", (QUEUES.get(queue, OTHER),), count))
    figures.show(samples, now.timestamp())


_CONNECTIONS = text("""
    SELECT application_name, count(*),
        count(*) FILTER (WHERE wait_event_type = 'Lock'),
        max(extract(epoch FROM clock_timestamp() - query_start))
            FILTER (WHERE state = 'active' AND pid <> pg_backend_pid())
    FROM pg_stat_activity
    WHERE backend_type = 'client backend' AND datname = current_database()
    GROUP BY application_name
""")
_DATABASE = text("""
    SELECT current_setting('max_connections')::int, pg_database_size(datname),
        xact_commit, xact_rollback, blks_hit, blks_read
    FROM pg_stat_database WHERE datname = current_database()
""")


async def _server(session: AsyncSession) -> list[Sample]:
    connections = dict.fromkeys((API, WORKER, RUNS, OTHER), 0)
    waiting, longest = 0, 0.0
    for name, count, locked, seconds in await session.execute(_CONNECTIONS):
        connections[program_of(name)] += count
        waiting += locked
        longest = max(longest, float(seconds or 0))
    most, size, committed, rolled_back, hit, read = (await session.execute(_DATABASE)).one()
    return [
        *(("lawc_db_connections", (name,), count) for name, count in connections.items()),
        ("lawc_db_connections_max", (), most),
        ("lawc_db_size_bytes", (), size),
        ("lawc_db_transactions_total", ("committed",), committed),
        ("lawc_db_transactions_total", ("rolled back",), rolled_back),
        ("lawc_db_blocks_total", ("memory",), hit),
        ("lawc_db_blocks_total", ("disk",), read),
        ("lawc_db_longest_query_seconds", (), longest),
        ("lawc_db_waiting_for_lock", (), waiting),
    ]


# A table's own size has its long texts (TOAST) in it.
_PARTS = text("""
    SELECT relname, pg_table_size(oid), pg_indexes_size(oid)
    FROM pg_class
    WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace
""")


async def _parts(session: AsyncSession) -> Iterator[Sample]:
    sizes: dict[str, int] = {}
    for table, rows, indexes in await session.execute(_PARTS):
        sizes[table] = rows or 0
        sizes[f"{table}: indexes"] = indexes or 0
    ranked = sorted(sizes.items(), key=lambda part: (-part[1], part[0]))
    shown = [*ranked[:BIGGEST], (REST, sum(size for _, size in ranked[BIGGEST:]))]
    return (("lawc_db_part_bytes", (part,), size) for part, size in shown)


# A job without a time of its own is due from when it was put in the queue.
_NOW = text("""
    WITH job AS (
        SELECT queue_name, status, scheduled_at, coalesce(scheduled_at, (
            SELECT max(at) FROM procrastinate_events
            WHERE job_id = procrastinate_jobs.id AND type IN ('deferred', 'deferred_for_retry')
        )) AS due_at
        FROM procrastinate_jobs WHERE status IN ('todo', 'doing')
    )
    SELECT queue_name,
        CASE WHEN status = 'doing' THEN 'running' WHEN scheduled_at > now() THEN 'later'
            ELSE 'due' END AS state,
        count(*), max(extract(epoch FROM now() - due_at))
    FROM job GROUP BY 1, 2
""")


async def _jobs_now(session: AsyncSession) -> list[Sample]:
    jobs = {(queue, state): 0 for queue in QUEUES.values() for state in ("running", "due", "later")}
    waits = dict.fromkeys(QUEUES.values(), 0.0)
    for queue, state, count, seconds in await session.execute(_NOW):
        name = QUEUES.get(queue, OTHER)
        jobs[name, state] = jobs.get((name, state), 0) + count
        if state == "due":
            waits[name] = max(waits.get(name, 0.0), float(seconds or 0))
    return [
        *(("lawc_jobs", labels, count) for labels, count in jobs.items()),
        *(("lawc_jobs_longest_wait_seconds", (name,), wait) for name, wait in waits.items()),
    ]


# The events have no index on their time and are never deleted. Their ids follow it, so this
# walks the ids back to the last event of before the day. A `scheduled` event has the time that
# the job is planned for, not its own.
_BEFORE_THE_DAY = text("""
    SELECT id FROM procrastinate_events
    WHERE at < now() - interval '1 day' AND type <> 'scheduled' ORDER BY id DESC LIMIT 1
""")
# `:before` is a value, not a subquery: Postgres then knows that few events come after it, and
# does not read every job there ever was.
_DAY = text("""
    WITH ended AS (
        SELECT job_id, type, at FROM procrastinate_events
        WHERE id > :before AND type IN ('succeeded', 'failed', 'aborted')
    ), took AS (
        SELECT job_id, type, extract(epoch FROM at - (
            SELECT max(started.at) FROM procrastinate_events AS started
            WHERE started.job_id = ended.job_id AND started.type = 'started'
                AND started.at <= ended.at
        )) AS seconds
        FROM ended
    )
    SELECT queue_name, count(*) FILTER (WHERE type = 'succeeded'),
        count(*) FILTER (WHERE type = 'failed'),
        count(*) FILTER (WHERE type = 'aborted'),
        percentile_cont(0.5) WITHIN GROUP (ORDER BY seconds), max(seconds)
    FROM took JOIN procrastinate_jobs AS job ON job.id = took.job_id
    GROUP BY queue_name
""")


async def _jobs_of_a_day(session: AsyncSession) -> list[Sample]:
    results = ("finished", "failed", "cut short")
    ended = {(queue, result): 0 for queue in QUEUES.values() for result in results}
    samples: list[Sample] = []
    before = await session.scalar(_BEFORE_THE_DAY) or 0
    for queue, *counts, half, longest in await session.execute(_DAY, {"before": before}):
        name = QUEUES.get(queue)
        if name is None:  # a queue of an older version
            continue
        ended.update({(name, result): count for result, count in zip(results, counts, strict=True)})
        for figure, seconds in (("half", half), ("longest", longest)):
            if seconds is not None:
                samples.append(("lawc_jobs_day_seconds", (name, figure), float(seconds)))
    return [*(("lawc_jobs_day", labels, count) for labels, count in ended.items()), *samples]


async def _requests(session: AsyncSession, hosts: list[str], now: datetime) -> list[Sample]:
    """The slot that goes on is left out: its requests are still coming in."""
    going_on = datetime.fromtimestamp(now.timestamp() // SLOT.seconds * SLOT.seconds, UTC)
    found = await session.execute(
        select(FetchSlot.host, func.sum(FetchSlot.requests))
        .where(FetchSlot.started_at >= going_on - SLOT, FetchSlot.started_at < going_on)
        .group_by(FetchSlot.host)
    )
    requests = {host: int(count) for host, count in found}
    minutes = SLOT / timedelta(minutes=1)
    return [
        ("lawc_fetch_host_per_minute", (host,), requests.get(host, 0) / minutes) for host in hosts
    ]

"""Incidents: one broken source being healed, from its failed run to a reviewed fix (W12).

An incident opens when W10's triage asks for one (`Action.OPEN_INCIDENT`, after drift that
quarantined a run). A second failure of the same source while the first is not healed
joins it: there is at most one active incident per source. It closes (`healed`) when the
source publishes again, whoever fixed it. In between, `lawc.healer.driver` moves it:

    open ──> investigating ──> fix_proposed ──> healed
      │           │  │  └────> partly_healed ─┘   ^
      │           │  └───────> unhealed ──────────┘
      │           │            (also: the session was lost, `sweep_stale`)
      │           └──> open (the session could not start)
      └──> unhealed (no session can run: the budget is spent)

`TRANSITIONS` is the whole table; any other move raises `InvalidTransitionError`. Every
move is a compare-and-set on the state in the store, so two workers cannot both move the
same incident.

A worker killed mid-session (every deploy) never ends its session, so an incident can be
left `investigating`. One `investigating` for longer than `stale_after` (twice the
session timeout) has lost its session: `sweep_stale` moves it to `unhealed` ("session
lost"), which alerts and lets it be healed again. The worker sweeps at start, and the
triage and heal jobs before they act.

The store is a protocol (`IncidentStore`): `SqlIncidentStore` keeps incidents in the
`incident` table, and `InMemoryIncidentStore` is the fake for tests. After every change
`IncidentTracker` sets the gauge `lawc_healer_incidents{source,state}`, the number of the
source's incidents in each state, which Grafana's heal-status alerts read, and
`lawc_healer_investigating_since_timestamp_seconds{source}`, when the source's current
session started (docs/health.md §7.3; docs/repair-agent.md §9).
"""

import logging
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from prometheus_client import REGISTRY, CollectorRegistry, Gauge
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models import RunVerdict
from lawc.db.models.healer import Incident, IncidentState
from lawc.health.triage import Action, TriageDecision

log = logging.getLogger(__name__)

__all__ = [
    "ACTIVE",
    "ALERTING",
    "DEFAULT_STALE_AFTER",
    "TRANSITIONS",
    "InMemoryIncidentStore",
    "IncidentExistsError",
    "IncidentMetrics",
    "IncidentRecord",
    "IncidentState",
    "IncidentStore",
    "IncidentTracker",
    "InvalidTransitionError",
    "SqlIncidentStore",
    "StaleIncidentError",
]

S = IncidentState
TRANSITIONS: Mapping[IncidentState, frozenset[IncidentState]] = {
    S.OPEN: frozenset({S.INVESTIGATING, S.UNHEALED, S.HEALED}),
    S.INVESTIGATING: frozenset({S.FIX_PROPOSED, S.PARTLY_HEALED, S.UNHEALED, S.OPEN}),
    S.FIX_PROPOSED: frozenset({S.HEALED, S.UNHEALED, S.INVESTIGATING}),
    S.PARTLY_HEALED: frozenset({S.HEALED, S.UNHEALED, S.INVESTIGATING}),
    S.UNHEALED: frozenset({S.INVESTIGATING, S.HEALED}),
    S.HEALED: frozenset(),
}
"""Every allowed move. `healed` is final: a later failure opens a new incident."""

ACTIVE = frozenset(state for state in IncidentState if state is not S.HEALED)
"""States of an incident still open: one per source at most."""

ALERTING = (S.FIX_PROPOSED, S.PARTLY_HEALED, S.UNHEALED)
"""States the owner is told about (deploy/grafana/alerts/ reads the gauge for these)."""

DEFAULT_STALE_AFTER = timedelta(seconds=2 * 1800)
"""Twice the default `LAWC_HEALER_SESSION_TIMEOUT_SECONDS`; the worker passes its own."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def new_incident_key(now: datetime) -> str:
    """A key that names an incident outside the database, such as `20261215-3fa9c1`."""
    return f"{now.astimezone(UTC):%Y%m%d}-{secrets.token_hex(3)}"


class InvalidTransitionError(ValueError):
    """The move is not in `TRANSITIONS`."""


class StaleIncidentError(RuntimeError):
    """The incident's state changed since it was read: another process moved it."""


class IncidentExistsError(RuntimeError):
    """The source already has an active incident."""


@dataclass(frozen=True)
class IncidentRecord:
    """An incident as the healer sees it; `IncidentStore` keeps it (docs/repair-agent.md §9)."""

    key: str
    source_key: str
    state: IncidentState
    run_id: int
    last_run_id: int
    reason: str
    opened_at: datetime
    updated_at: datetime
    checks: tuple[str, ...] = ()
    route: str | None = None
    attempts: int = 0
    session_key: str | None = None
    detail: str | None = None
    proposal: Mapping[str, Any] | None = None
    replay: Mapping[str, Any] | None = None
    branch: str | None = None
    pr_number: int | None = None
    pr_url: str | None = None
    closed_at: datetime | None = None
    # When the current session started; set while `investigating`, else None.
    investigating_since: datetime | None = None

    @property
    def active(self) -> bool:
        return self.state in ACTIVE


class IncidentStore(Protocol):
    """Where incidents live. Each method is one transaction."""

    async def active_for(self, source_key: str) -> IncidentRecord | None:
        """The source's incident that is not `healed`, if any."""
        ...

    async def get(self, key: str) -> IncidentRecord | None: ...

    async def create(self, incident: IncidentRecord) -> IncidentRecord:
        """Store a new incident. IncidentExistsError if the source has an active one."""
        ...

    async def save(self, incident: IncidentRecord, *, expected: IncidentState) -> IncidentRecord:
        """Replace the stored incident, only if its state is still `expected`.

        StaleIncidentError otherwise (or if it does not exist).
        """
        ...

    async def counts(self) -> dict[tuple[str, IncidentState], int]:
        """How many incidents each source has in each state (absent pairs are 0)."""
        ...

    async def investigating(self) -> list[IncidentRecord]:
        """Every incident now `investigating`."""
        ...


@dataclass
class InMemoryIncidentStore:
    """An `IncidentStore` in a dict: for tests, and anywhere nothing must persist."""

    incidents: dict[str, IncidentRecord] = field(default_factory=dict)

    async def active_for(self, source_key: str) -> IncidentRecord | None:
        return next(
            (i for i in self.incidents.values() if i.source_key == source_key and i.active), None
        )

    async def get(self, key: str) -> IncidentRecord | None:
        return self.incidents.get(key)

    async def create(self, incident: IncidentRecord) -> IncidentRecord:
        if incident.key in self.incidents:
            msg = f"incident {incident.key} exists"
            raise IncidentExistsError(msg)
        if incident.active and await self.active_for(incident.source_key) is not None:
            msg = f"{incident.source_key} already has an active incident"
            raise IncidentExistsError(msg)
        self.incidents[incident.key] = incident
        return incident

    async def save(self, incident: IncidentRecord, *, expected: IncidentState) -> IncidentRecord:
        stored = self.incidents.get(incident.key)
        if stored is None or stored.state is not expected:
            msg = f"incident {incident.key} is no longer {expected.value}"
            raise StaleIncidentError(msg)
        self.incidents[incident.key] = incident
        return incident

    async def counts(self) -> dict[tuple[str, IncidentState], int]:
        counts: dict[tuple[str, IncidentState], int] = {}
        for incident in self.incidents.values():
            pair = (incident.source_key, incident.state)
            counts[pair] = counts.get(pair, 0) + 1
        return counts

    async def investigating(self) -> list[IncidentRecord]:
        return [i for i in self.incidents.values() if i.state is IncidentState.INVESTIGATING]


def _record(row: Incident) -> IncidentRecord:
    return IncidentRecord(
        key=row.key,
        source_key=row.source_key,
        state=row.state,
        run_id=row.run_id,
        last_run_id=row.last_run_id,
        reason=row.reason,
        opened_at=row.opened_at,
        updated_at=row.updated_at,
        checks=tuple(row.checks),
        route=row.route,
        attempts=row.attempts,
        session_key=row.session_key,
        detail=row.detail,
        proposal=row.proposal,
        replay=row.replay,
        branch=row.branch,
        pr_number=row.pr_number,
        pr_url=row.pr_url,
        closed_at=row.closed_at,
        investigating_since=row.investigating_since,
    )


def _columns(incident: IncidentRecord) -> dict[str, Any]:
    return {
        "source_key": incident.source_key,
        "state": incident.state,
        "run_id": incident.run_id,
        "last_run_id": incident.last_run_id,
        "reason": incident.reason,
        "opened_at": incident.opened_at,
        "updated_at": incident.updated_at,
        "checks": list(incident.checks),
        "route": incident.route,
        "attempts": incident.attempts,
        "session_key": incident.session_key,
        "detail": incident.detail,
        "proposal": dict(incident.proposal) if incident.proposal is not None else None,
        "replay": dict(incident.replay) if incident.replay is not None else None,
        "branch": incident.branch,
        "pr_number": incident.pr_number,
        "pr_url": incident.pr_url,
        "closed_at": incident.closed_at,
        "investigating_since": incident.investigating_since,
    }


class SqlIncidentStore:
    """An `IncidentStore` on the `incident` table (migration 0007)."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def active_for(self, source_key: str) -> IncidentRecord | None:
        async with self._sessions() as session:
            row = await session.scalar(
                select(Incident).where(
                    Incident.source_key == source_key, Incident.state != IncidentState.HEALED
                )
            )
            return _record(row) if row is not None else None

    async def get(self, key: str) -> IncidentRecord | None:
        async with self._sessions() as session:
            row = await session.scalar(select(Incident).where(Incident.key == key))
            return _record(row) if row is not None else None

    async def create(self, incident: IncidentRecord) -> IncidentRecord:
        try:
            async with self._sessions() as session, session.begin():
                session.add(Incident(key=incident.key, **_columns(incident)))
        except IntegrityError as error:
            if "ix_incident_source_key_active" in str(error) or "uq_incident_key" in str(error):
                msg = f"{incident.source_key} already has an active incident"
                raise IncidentExistsError(msg) from error
            raise
        return incident

    async def save(self, incident: IncidentRecord, *, expected: IncidentState) -> IncidentRecord:
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                update(Incident)
                .where(Incident.key == incident.key, Incident.state == expected)
                .values(**_columns(incident))
                .returning(Incident.id)
            )
            if result.first() is None:
                msg = f"incident {incident.key} is no longer {expected.value}"
                raise StaleIncidentError(msg)
        return incident

    async def counts(self) -> dict[tuple[str, IncidentState], int]:
        async with self._sessions() as session:
            rows = await session.execute(
                select(Incident.source_key, Incident.state, func.count()).group_by(
                    Incident.source_key, Incident.state
                )
            )
            return {(source, state): count for source, state, count in rows}

    async def investigating(self) -> list[IncidentRecord]:
        async with self._sessions() as session:
            rows = await session.scalars(
                select(Incident)
                .where(Incident.state == IncidentState.INVESTIGATING)
                .order_by(Incident.id)
            )
            return [_record(row) for row in rows]


class IncidentMetrics:
    """The incidents' gauges: a contract with Grafana (docs/health.md §7.3).

    `lawc_healer_incidents{source,state}`, the number of the source's incidents now in
    each state. Every state of every source seen is set, zeros included, so an alert
    resolves when its count falls to 0.

    `lawc_healer_investigating_since_timestamp_seconds{source}`, the Unix time the
    source's current session started, or 0 when none is investigating. A timestamp, not
    an age, so it stays right between refreshes: Grafana alerts on `time() - it` past
    twice the session timeout.
    """

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.registry = registry
        self.incidents = Gauge(
            "lawc_healer_incidents",
            "The source's incidents now in each state.",
            ["source", "state"],
            registry=registry,
        )
        self.investigating = Gauge(
            "lawc_healer_investigating_since_timestamp_seconds",
            "When the source's current repair session started (Unix time); 0 when none is.",
            ["source"],
            registry=registry,
        )
        self._sources: set[str] = set()

    def publish(
        self,
        counts: Mapping[tuple[str, IncidentState], int],
        investigating: Iterable[IncidentRecord] = (),
    ) -> None:
        since = {
            incident.source_key: incident.investigating_since
            for incident in investigating
            if incident.investigating_since is not None
        }
        self._sources |= {source for source, _ in counts} | set(since)
        for source in sorted(self._sources):
            for state in IncidentState:
                self.incidents.labels(source=source, state=state.value).set(
                    counts.get((source, state), 0)
                )
            started = since.get(source)
            self.investigating.labels(source=source).set(
                started.timestamp() if started is not None else 0
            )

    def value(self, source: str, state: IncidentState) -> float:
        """The gauge's current value (for tests and logs); 0 if never set."""
        sample = self.registry.get_sample_value(
            "lawc_healer_incidents", {"source": source, "state": state.value}
        )
        return sample or 0.0

    def investigating_since(self, source: str) -> float:
        """The source's session start as Unix time (for tests and logs); 0 if none."""
        sample = self.registry.get_sample_value(
            "lawc_healer_investigating_since_timestamp_seconds", {"source": source}
        )
        return sample or 0.0


# The process-wide gauge, on the default registry that /metrics serves.
INCIDENT_METRICS = IncidentMetrics()


class IncidentTracker:
    """Opens, moves and closes incidents, and keeps the gauges in step with the store.

    `stale_after` is how long an incident may be `investigating` before its session
    counts as lost: twice `LAWC_HEALER_SESSION_TIMEOUT_SECONDS` (the worker passes it).
    """

    def __init__(
        self,
        store: IncidentStore,
        *,
        metrics: IncidentMetrics | None = None,
        clock: Callable[[], datetime] = _utcnow,
        new_key: Callable[[datetime], str] = new_incident_key,
        stale_after: timedelta = DEFAULT_STALE_AFTER,
    ) -> None:
        self.store = store
        self.metrics = metrics or INCIDENT_METRICS
        self.stale_after = stale_after
        self._clock = clock
        self._new_key = new_key

    def is_stale(self, incident: IncidentRecord) -> bool:
        """True for an incident `investigating` for longer than `stale_after`."""
        since = incident.investigating_since
        return (
            incident.state is IncidentState.INVESTIGATING
            and since is not None
            and self._clock() - since > self.stale_after
        )

    async def sweep_stale(self) -> list[IncidentRecord]:
        """Move every stale `investigating` incident to `unhealed`; return those moved.

        Its session was lost (the worker stopped mid-session), so nothing else would
        ever move it. Compare-and-set: a session that ends first wins, and its incident
        is skipped here.
        """
        moved: list[IncidentRecord] = []
        for incident in await self.store.investigating():
            if not self.is_stale(incident):
                continue
            try:
                moved.append(await self._session_lost(incident))
            except StaleIncidentError:
                log.info(
                    "stale incident moved by its session first",
                    extra={"source": incident.source_key, "incident": incident.key},
                )
        return moved

    async def _session_lost(self, incident: IncidentRecord) -> IncidentRecord:
        since = incident.investigating_since
        started = f"{since:%Y-%m-%d %H:%M} UTC" if since is not None else "an unknown time"
        return await self.transition(
            incident,
            IncidentState.UNHEALED,
            detail=(
                f"session lost: investigating since {started}, longer than "
                f"{int(self.stale_after.total_seconds())} s (twice the session timeout) "
                f"with no outcome; the worker likely stopped mid-session "
                f"({incident.session_key or 'no session key'})"
            ),
        )

    async def on_triage(self, decision: TriageDecision) -> IncidentRecord | None:
        """React to a judged run: open or join an incident, or heal the active one.

        The worker's triage job gives it each `HealthEvaluator` decision whose verdict
        was stored (`lawc.runs.jobs`). A `publishable` run heals the source's active
        incident, unless a live session is investigating it (the incident is returned as
        it is); a stale one (`is_stale`) is moved to `unhealed` first, then heals. A
        decision with `open_incident` opens one, or joins the active one. Anything else
        changes nothing and returns None: also a run that published and got too little
        (`decision.short`), which says nothing about what it did not get.
        """
        if decision.verdict is RunVerdict.PUBLISHABLE and decision.short:
            return None
        if decision.verdict is RunVerdict.PUBLISHABLE:
            active = await self.store.active_for(decision.source_key)
            if active is None:
                return None
            if self.is_stale(active):
                active = await self._session_lost(active)
            if active.state is IncidentState.INVESTIGATING:
                # A session is running: its outcome comes first, and the next
                # publishable run closes the incident (`investigating` never heals).
                log.info(
                    "run published during a heal session: incident left investigating",
                    extra={
                        "source": active.source_key,
                        "incident": active.key,
                        "run_id": decision.run_id,
                    },
                )
                return active
            return await self.transition(
                active,
                IncidentState.HEALED,
                detail=f"run {decision.run_id} published",
                last_run_id=max(active.last_run_id, decision.run_id),
            )
        if Action.OPEN_INCIDENT in decision.actions:
            return await self.open(decision)
        return None

    async def open(self, decision: TriageDecision) -> IncidentRecord:
        """A new incident for the decision's run, or the source's active one, joined."""
        now = self._clock()
        active = await self.store.active_for(decision.source_key)
        if active is None:
            incident = IncidentRecord(
                key=self._new_key(now),
                source_key=decision.source_key,
                state=IncidentState.OPEN,
                run_id=decision.run_id,
                last_run_id=decision.run_id,
                reason=decision.reason,
                checks=tuple(check.value for check in decision.checks),
                route=decision.route,
                opened_at=now,
                updated_at=now,
                detail="opened from the run's triage",
            )
            try:
                created = await self.store.create(incident)
            except IncidentExistsError:
                # Another worker opened it between the read and the write: join that one.
                return await self.open(decision)
            log.warning(
                "incident opened",
                extra={
                    "source": created.source_key,
                    "incident": created.key,
                    "run_id": created.run_id,
                    "reason": created.reason,
                },
            )
            await self.refresh_metrics()
            return created
        joined = replace(
            active, last_run_id=max(active.last_run_id, decision.run_id), updated_at=now
        )
        saved = await self.store.save(joined, expected=active.state)
        log.info(
            "run joined an active incident",
            extra={"source": saved.source_key, "incident": saved.key, "run_id": decision.run_id},
        )
        return saved

    async def transition(
        self,
        incident: IncidentRecord,
        to: IncidentState,
        *,
        detail: str,
        **changes: Any,
    ) -> IncidentRecord:
        """Move `incident` to `to`, with `detail` saying why and `changes` to other fields.

        InvalidTransitionError for a move `TRANSITIONS` does not allow; StaleIncidentError
        if the stored incident is no longer in `incident.state`.
        """
        if to not in TRANSITIONS[incident.state]:
            msg = f"incident {incident.key}: {incident.state.value} cannot move to {to.value}"
            raise InvalidTransitionError(msg)
        now = self._clock()
        moved = replace(
            incident,
            state=to,
            detail=detail,
            updated_at=max(now, incident.opened_at),
            closed_at=now if to is IncidentState.HEALED else None,
            investigating_since=now if to is IncidentState.INVESTIGATING else None,
            **changes,
        )
        saved = await self.store.save(moved, expected=incident.state)
        level = logging.WARNING if to in ALERTING else logging.INFO
        log.log(
            level,
            "incident %s",
            to.value,
            extra={
                "source": saved.source_key,
                "incident": saved.key,
                "from_state": incident.state.value,
                "state": to.value,
                "detail": detail,
            },
        )
        await self.refresh_metrics()
        return saved

    async def refresh_metrics(self) -> None:
        """Set the gauges from the store. The worker calls it at start, too."""
        self.metrics.publish(await self.store.counts(), await self.store.investigating())

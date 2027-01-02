"""The rules of a host's pace: the rate in force, what a sign of trouble does, and what the
owner may set (docs/fetch-layer.md §3).

Each function changes a `FetchHost` row and returns what happened, for the record. They
read no database and no clock: `SharedPace` calls them for an answer, `lawc rates` for the
owner, both with the row locked.
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from lawc.db.models.fetch import FetchHost, FetchHostEventKind
from lawc.fetch.policy import HostPolicy

SLOT = timedelta(minutes=5)
FULL_SLOT_SHARE = 0.75
TRIAL_SLOTS = 288
"""A trial holds after 24 hours of collecting: 288 slots of five minutes."""
SETTLE = timedelta(minutes=10)
"""After a change, signs count again after this long, so that one problem counts once."""
SLOW_FOR = timedelta(hours=1)
LESS = 80
"""After a 429 a host is asked at this part of its rate, in percent: the owner's rule of
2027-01-01 for every portal. A `Retry-After` without a 429 only pauses it (2027-01-02)."""
HALF = 50
"""No sign makes a host slower than this part of its rate, in percent."""
STRAIN_ERRORS = 3
STRAIN_ONE_IN = 5
MAX_STEP = 1.25


class RateRefusedError(ValueError):
    """The owner asked for a change that the rules do not allow."""


@dataclass(frozen=True, slots=True)
class Change:
    """One thing that happened to a host's pace, for `fetch_host_event`."""

    kind: FetchHostEventKind
    old_rate: int
    new_rate: int
    why: str = ""


def set_or_start_rate(row: FetchHost, policy: HostPolicy) -> int:
    """The rate the owner set, or the start rate when it is missing or out of bounds.

    `SharedPace` has the same rule in SQL; a test compares the two."""
    rate = row.rate_per_minute
    return rate if rate is not None and 1 <= rate <= policy.ceiling else policy.start_per_minute


def rate_in_force(row: FetchHost, policy: HostPolicy, now: datetime) -> int:
    """The rate for the next request, in requests per minute."""
    rate = set_or_start_rate(row, policy)
    return max(1, rate * slow_percent(row) // 100) if is_slow(row, now) else rate


def is_slow(row: FetchHost, now: datetime) -> bool:
    return row.slow_until is not None and row.slow_until > now


def slow_percent(row: FetchHost) -> int:
    """The part of its rate at which a slow host is asked."""
    return HALF if row.slow_percent is None else row.slow_percent


def speed(row: FetchHost) -> str:
    """The same in words, for a host that is slow."""
    percent = slow_percent(row)
    return "half speed" if percent == HALF else f"{percent}% speed"


def held_rate(row: FetchHost, policy: HostPolicy) -> int:
    """The last rate that held. The start rate counts as held, the ceiling always wins."""
    held = row.held_per_minute
    return min(held, policy.ceiling) if held is not None and held >= 1 else policy.start_per_minute


def _largest_step(held: int) -> int:
    return max(held + 1, math.floor(held * MAX_STEP))


def next_step(held: int, policy: HostPolicy) -> int:
    """The highest rate that `set_rate` takes while `held` is the last rate that held."""
    return min(policy.ceiling, _largest_step(held))


def open_command(row: FetchHost, policy: HostPolicy, most: int | None = None) -> str:
    """How the owner opens the host: at the rate that held, or at `most` when that is lower.
    A message names it before any words of the portal."""
    held = held_rate(row, policy)
    rate = held if most is None else max(1, min(most, held))
    return f"`lawc rates open {row.host} --rate {rate} --by WHO --why WHY`"


def set_rate(row: FetchHost, policy: HostPolicy, now: datetime, rate: int) -> list[Change]:
    """The owner sets a rate. Above the last one that held, a trial starts."""
    old, held = set_or_start_rate(row, policy), held_rate(row, policy)
    if row.closed_at is not None:
        command = open_command(row, policy, most=rate)
        msg = f"{row.host} is closed; {command} opens it. {row.closed_reason}"
        raise RateRefusedError(msg)
    if rate < 1:
        msg = "a rate is at least 1 request a minute"
        raise RateRefusedError(msg)
    if rate > policy.ceiling:
        msg = f"{rate} is too high for {row.host}: its ceiling is {policy.ceiling} a minute"
        raise RateRefusedError(msg)
    if rate > (most := _largest_step(held)):
        msg = (
            f"{rate} is too big a step for {row.host}: {held} a minute is the last rate that "
            f"held, so the next step is at most {most}"
        )
        raise RateRefusedError(msg)
    if rate == old:
        msg = f"the rate of {row.host} is already {rate} a minute"
        raise RateRefusedError(msg)
    row.rate_per_minute, row.held_per_minute = rate, held
    row.trial_since = now if rate > held else None
    row.changed_at = now
    return [Change(FetchHostEventKind.SET, old, rate)]


def go_back(
    row: FetchHost, policy: HostPolicy, now: datetime, why: str, *, asked_for_less: bool = False
) -> list[Change]:
    """A sign of trouble: end the trial, or lower the rate until an hour has no sign.

    To half. When the host itself `asked_for_less` (a 429), by a fifth (`LESS`), and by a
    fifth again at each further sign, but never below half.

    A sign within `SETTLE` of a change does not count, so one problem counts once. But a host
    that asked for less and then breaks down goes to half at once."""
    above_half = is_slow(row, now) and slow_percent(row) > HALF and row.trial_since is None
    settling = row.changed_at is not None and now < row.changed_at + SETTLE
    if settling and (asked_for_less or not above_half):
        return []
    if row.trial_since is not None:
        return _end_trial(row, policy, now, why)
    before = slow_percent(row) if is_slow(row, now) else 100
    old = rate_in_force(row, policy, now)
    row.slow_until = now + SLOW_FOR
    row.slow_percent = max(HALF, before * LESS // 100) if asked_for_less else HALF
    rate = rate_in_force(row, policy, now)
    if before < 100 and rate == old:
        return []
    row.changed_at = now
    return [Change(FetchHostEventKind.SLOWED, old, rate, why)]


def _end_trial(row: FetchHost, policy: HostPolicy, now: datetime, why: str) -> list[Change]:
    old, held = set_or_start_rate(row, policy), held_rate(row, policy)
    row.rate_per_minute, row.trial_since, row.changed_at = held, None, now
    return [Change(FetchHostEventKind.TRIAL_ENDED, old, held, why)]


def pause(
    row: FetchHost, policy: HostPolicy, now: datetime, seconds: float, why: str
) -> list[Change]:
    """The host asked for a pause. A pause in force can only become longer."""
    until = now + timedelta(seconds=seconds)
    running = row.paused_until is not None and row.paused_until > now
    if row.paused_until is None or until > row.paused_until:
        row.paused_until, row.pause_reason = until, why
    if running:
        return []
    rate = rate_in_force(row, policy, now)
    return [Change(FetchHostEventKind.PAUSED, rate, rate, f"for {seconds:.0f}s: {why}")]


def resume(
    row: FetchHost, policy: HostPolicy, now: datetime, seen: datetime | None
) -> list[Change]:
    """The owner ends a pause that the host asked for. `seen` is its end as the command read it
    a moment before: a pause that got longer while the command ran stays. This opens no closed
    host, and the rate, a trial and a lower speed stay as they are. The host can ask for a pause
    again."""
    if row.paused_until is None or row.paused_until <= now:
        msg = f"{row.host} has no pause to end"
        raise RateRefusedError(msg)
    if seen is None or row.paused_until > seen:
        msg = (
            f"{row.host} asked for a longer pause just now, so nothing was changed. `lawc rates` "
            f"shows it, and `lawc rates resume {row.host} --by WHO --why WHY` ends it"
        )
        raise RateRefusedError(msg)
    row.paused_until = row.pause_reason = None
    rate = rate_in_force(row, policy, now)
    return [Change(FetchHostEventKind.RESUMED, rate, rate)]


def close(row: FetchHost, policy: HostPolicy, now: datetime, who: str, why: str) -> list[Change]:
    """Close the host for every process, until the owner opens it again."""
    if row.closed_at is not None:
        return []
    changes = [] if row.trial_since is None else _end_trial(row, policy, now, why)
    rate = set_or_start_rate(row, policy)
    row.closed_at, row.closed_by, row.closed_reason = now, who, why
    return [*changes, Change(FetchHostEventKind.CLOSED, rate, rate, why)]


def reopen(row: FetchHost, policy: HostPolicy, now: datetime, rate: int) -> list[Change]:
    """The owner opens a closed host. The rate given counts as the last one that held, so
    every step up from there is a trial. A pause the host asked for stays."""
    old, held = set_or_start_rate(row, policy), held_rate(row, policy)
    if row.closed_at is None:
        msg = f"{row.host} is not closed"
        raise RateRefusedError(msg)
    if not 1 <= rate <= held:
        msg = f"{row.host} opens at a rate that held: at least 1 and at most {held} a minute"
        raise RateRefusedError(msg)
    row.closed_at = row.closed_by = row.closed_reason = None
    row.rate_per_minute = row.held_per_minute = rate
    row.trial_since = row.slow_until = row.slow_percent = None
    row.changed_at = row.opened_at = now
    return [Change(FetchHostEventKind.OPENED, old, rate)]


def is_strain(*, requests: int, errors: int) -> bool:
    """Whether the server errors and missing answers of ten minutes say "too much"."""
    return errors >= STRAIN_ERRORS and errors * STRAIN_ONE_IN >= requests


def full_slot_requests(rate: int) -> int:
    """The requests that make a slot count for a trial at `rate`."""
    minutes = SLOT.total_seconds() / 60
    return math.ceil(rate * minutes * FULL_SLOT_SHARE)


def hold(row: FetchHost, policy: HostPolicy, *, full_slots: int) -> list[Change]:
    """End a trial that has collected long enough: its rate is the last one that held."""
    if row.trial_since is None or full_slots < TRIAL_SLOTS:
        return []
    old, rate = held_rate(row, policy), set_or_start_rate(row, policy)
    row.held_per_minute, row.trial_since = rate, None
    why = f"{full_slots * SLOT.total_seconds() / 3600:.0f} hours of collecting with no strain"
    return [Change(FetchHostEventKind.TRIAL_HELD, old, rate, why)]

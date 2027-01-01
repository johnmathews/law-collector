"""When a caller gives up a host that does not answer (docs/fetch-layer.md §3.5).

A portal can accept each connection and never say anything. Each document then costs minutes of
timeouts, and the worker makes one run at a time, so every other source waits for hours (#167).
The Fetcher tells `Silences` how each request ended, after its retries, and asks it before each
request whether the host is still worth one. At the limit it first asks an address that answered
before once more: a row of broken documents is no dead portal. That helps a host only so often.
"""

from dataclasses import dataclass

from lawc.fetch.errors import NoAnswerError

_SHOWN = 200  # of the last error, which can quote the portal

NO_ANSWER = "no_answer"
"""The `stopped` of `run.stats` for a run that gave up a silent portal."""


@dataclass(frozen=True, slots=True)
class SilenceLimit:
    """A host comes to its limit after at least `requests` in a row without an answer, which
    together took at least `seconds`. Both, as neither a row of broken documents, which fail at
    once, nor a few that time out say that the whole portal is down.

    It is given up the `times`-th time, or earlier when no address of it answers any more. In
    between, an address that answered before did so again, and nothing else. When that is a
    document, it is given up the `with_a_document`-th time
    (`lawc.fetch.fetcher.fetching_a_document`)."""

    requests: int
    seconds: float
    times: int = 1
    with_a_document: int = 1


RUN_SILENCE = SilenceLimit(requests=5, seconds=30 * 60, times=3, with_a_document=12)
"""For a run, whatever its source, but not for a backfill. One request without an answer takes 6
minutes at most (three tries at a read timeout of 120 s), so a dead portal ends a run after 30 to 40
minutes, and one that answers its list but none of its documents after 1.5 to 2 hours. A 5xx that
comes at once takes 10 seconds with its retries, and 20 at most, so 90 broken documents in a row do
not reach the limit. A copying run that can still get a document goes on for 6 to 7 hours without
any other: past some 60 that time out at 120 s. It is not endless, as a cache can give that one
document while the portal is dead."""


@dataclass(slots=True)
class _Row:
    """The requests without an answer since the host's last ordinary answer."""

    until: float
    """Up to when its time is counted: two requests side by side wait only once."""
    requests: int = 0
    seconds: float = 0.0
    last_error: str = ""
    still_there: int = 0
    """How often an address that answered before was asked once more, and answered."""
    requests_then: int = 0
    seconds_then: float = 0.0
    """`requests` and `seconds` at the last of those: the limit counts from there."""


class Silences:
    """What one caller heard of each host. Without a limit it gives up none."""

    def __init__(self, limit: SilenceLimit | None) -> None:
        self._limit = limit
        self._rows: dict[str, _Row] = {}

    def at_the_limit(self, host: str) -> bool:
        row = self._rows.get(host)
        if self._limit is None or row is None:
            return False
        return (
            row.requests - row.requests_then >= self._limit.requests
            and row.seconds - row.seconds_then >= self._limit.seconds
        )

    def for_the_last_time(self, host: str, *, document: bool) -> bool:
        """Whether a host at its limit is given up, whatever an address of it still answers:
        a `document`, or something else."""
        if self._limit is None:
            return False
        times = self._limit.with_a_document if document else self._limit.times
        return self._rows[host].still_there + 1 >= times

    def check(self, host: str) -> None:
        """Raise NoAnswerError when the host is at its limit."""
        if not self.at_the_limit(host):
            return
        row = self._rows[host]
        between = ""
        if row.still_there:
            often = "once" if row.still_there == 1 else f"{row.still_there} times"
            between = f"In between, it still answered another address {often}. "
        msg = (
            f"{host} gave an error or no answer to {row.requests} requests in a row, which took "
            f"{row.seconds / 60:.0f} minutes, so it is given up for now. {between}The last one: "
            f"{row.last_error}"
        )
        raise NoAnswerError(host, msg, row.requests)

    def answered(self, host: str, now: float) -> None:
        """The host is there, whatever it said. Also for a request that was still on its way when
        the limit was reached."""
        self._rows[host] = _Row(until=now)

    def still_there(self, host: str, now: float) -> None:
        """At the limit, an address that answered before did so again: the limit counts anew, but
        what came before is not forgotten. Says nothing new after an ordinary answer meanwhile."""
        if not self.at_the_limit(host):
            return
        row = self._rows[host]
        row.still_there += 1
        row.requests_then, row.seconds_then = row.requests, row.seconds
        row.until = max(row.until, now)

    def unanswered(self, host: str, started: float, now: float, reason: str) -> None:
        """A request that started at `started` ended without an answer, after its retries."""
        row = self._rows.setdefault(host, _Row(until=started))
        row.requests += 1
        row.seconds += max(0.0, now - max(started, row.until))
        row.until = max(row.until, now)
        row.last_error = " ".join(reason.split())[:_SHOWN]

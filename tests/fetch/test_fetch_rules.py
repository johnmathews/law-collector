"""The rules of a host's pace: what a sign does, what the owner may set (W61, design §5, §6).

They work on a `FetchHost` row in memory, so no database is needed."""

from datetime import UTC, datetime, timedelta

import pytest

from lawc.db.models.fetch import FetchHost, FetchHostEventKind
from lawc.fetch import rules
from lawc.fetch.policy import HostPolicy
from lawc.fetch.rules import RateRefusedError

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
POLICY = HostPolicy(
    accept="application/xml",
    rate_per_second=0.67,
    crawl_delay_seconds=1.5,
    ceiling_per_minute=60,
)


def host(**values: object) -> FetchHost:
    return FetchHost(host="portal.example", **values)


def kinds(events: list[rules.Change]) -> list[str]:
    return [event.kind.value for event in events]


@pytest.mark.parametrize(
    ("stored", "in_force"),
    [(None, 40), (48, 48), (60, 60), (1, 1), (61, 40), (0, 40), (-5, 40), (10**12, 40)],
)
def test_a_missing_or_wrong_rate_is_the_start_rate(stored: int | None, in_force: int) -> None:
    assert rules.rate_in_force(host(rate_per_minute=stored), POLICY, NOW) == in_force


def test_half_speed_ends_by_itself_and_is_at_least_one() -> None:
    row = host(rate_per_minute=45, slow_until=NOW + HOUR)
    assert rules.rate_in_force(row, POLICY, NOW) == 22
    assert rules.rate_in_force(row, POLICY, NOW + HOUR) == 45
    assert rules.rate_in_force(host(rate_per_minute=1, slow_until=NOW + HOUR), POLICY, NOW) == 1


def test_the_owner_starts_a_trial_one_step_up() -> None:
    row = host()
    [event] = rules.set_rate(row, POLICY, NOW, 48)
    assert (row.rate_per_minute, row.held_per_minute, row.trial_since) == (48, 40, NOW)
    assert (event.kind, event.old_rate, event.new_rate) == (FetchHostEventKind.SET, 40, 48)


@pytest.mark.parametrize(
    ("held", "rate", "why"),
    [
        (40, 51, "at most 50"),  # 25% above the rate that held
        (48, 61, "ceiling is 60"),
        (40, 0, "at least 1"),
        (40, 40, "already"),
    ],
)
def test_a_rate_out_of_bounds_is_refused_and_changes_nothing(
    held: int, rate: int, why: str
) -> None:
    row = host(rate_per_minute=held, held_per_minute=held)
    with pytest.raises(RateRefusedError, match=why):
        rules.set_rate(row, POLICY, NOW, rate)
    assert (row.rate_per_minute, row.held_per_minute, row.trial_since) == (held, held, None)


def test_a_step_counts_from_the_rate_that_held_and_not_from_the_trial() -> None:
    row = host(rate_per_minute=48, held_per_minute=40, trial_since=NOW)
    with pytest.raises(RateRefusedError, match="at most 50"):
        rules.set_rate(row, POLICY, NOW, 60)


def test_down_and_back_to_a_rate_that_held_is_no_trial() -> None:
    row = host(rate_per_minute=48, held_per_minute=48)
    rules.set_rate(row, POLICY, NOW, 20)
    assert (row.rate_per_minute, row.held_per_minute, row.trial_since) == (20, 48, None)
    rules.set_rate(row, POLICY, NOW, 48)
    assert (row.rate_per_minute, row.trial_since) == (48, None)


def test_a_very_low_rate_can_still_go_up() -> None:
    row = host(rate_per_minute=2, held_per_minute=2)
    rules.set_rate(row, POLICY, NOW, 3)
    assert row.rate_per_minute == 3


def test_a_ceiling_lowered_in_the_repository_also_lowers_the_rate_that_held() -> None:
    row = host(rate_per_minute=90, held_per_minute=90)
    assert rules.held_rate(row, POLICY) == 60


def test_a_sign_in_a_trial_goes_back_to_the_rate_that_held() -> None:
    row = host(
        rate_per_minute=48, held_per_minute=40, trial_since=NOW - HOUR, changed_at=NOW - HOUR
    )
    [event] = rules.go_back(row, POLICY, NOW, "HTTP 429")
    assert (row.rate_per_minute, row.trial_since, row.slow_until) == (40, None, None)
    assert (event.kind, event.old_rate, event.new_rate, event.why) == (
        FetchHostEventKind.TRIAL_ENDED,
        48,
        40,
        "HTTP 429",
    )


def test_server_errors_halve_the_rate_for_an_hour_and_only_once() -> None:
    row = host()
    [event] = rules.go_back(row, POLICY, NOW, "server errors")
    assert (event.kind, event.old_rate, event.new_rate) == (FetchHostEventKind.SLOWED, 40, 20)
    assert row.slow_until == NOW + HOUR
    # Within ten minutes it is the same problem.
    assert rules.go_back(row, POLICY, NOW + timedelta(minutes=9), "server errors") == []
    assert row.slow_until == NOW + HOUR
    # Later the hour starts again, still at half speed.
    later = NOW + timedelta(minutes=30)
    assert rules.go_back(row, POLICY, later, "server errors") == []
    assert row.slow_until == later + HOUR
    assert rules.rate_in_force(row, POLICY, later) == 20


def test_a_limit_takes_a_fifth_off_the_rate_each_time_and_never_more_than_half() -> None:
    row = host(rate_per_minute=60, held_per_minute=60)
    seen = []
    for minutes in (0, 10, 20, 30, 40):
        now = NOW + timedelta(minutes=minutes)
        events = rules.go_back(row, POLICY, now, "HTTP 429", asked_for_less=True)
        seen.append([(event.old_rate, event.new_rate) for event in events])
        assert row.slow_until == now + HOUR
    # 80% of the rate before each time, and never below half.
    assert seen == [[(60, 48)], [(48, 38)], [(38, 30)], [], []]
    over = NOW + timedelta(minutes=40) + HOUR
    assert rules.rate_in_force(row, POLICY, over) == 60
    # After an hour without a sign it starts again at 80%.
    [event] = rules.go_back(row, POLICY, over, "HTTP 429", asked_for_less=True)
    assert (event.old_rate, event.new_rate) == (60, 48)


def test_a_limit_after_server_errors_does_not_make_it_faster() -> None:
    row = host(rate_per_minute=60, held_per_minute=60)
    [event] = rules.go_back(row, POLICY, NOW, "server errors")
    assert (event.old_rate, event.new_rate) == (60, 30)
    # A 429 after that does not make it faster again.
    later = NOW + timedelta(minutes=30)
    assert rules.go_back(row, POLICY, later, "HTTP 429", asked_for_less=True) == []
    assert rules.rate_in_force(row, POLICY, later) == 30


@pytest.mark.parametrize("minutes", [0, 9, 10, 40])
@pytest.mark.parametrize("limits", [1, 2])
def test_server_errors_after_a_limit_halve_the_rate_at_once(limits: int, minutes: int) -> None:
    """The ten minutes after a change do not hold them off while the host is above half."""
    row = host(rate_per_minute=60, held_per_minute=60)
    now = NOW
    for n in range(limits):
        now = NOW + timedelta(minutes=10 * n)
        assert rules.go_back(row, POLICY, now, "HTTP 429", asked_for_less=True)
    slower = rules.rate_in_force(row, POLICY, now)
    later = now + timedelta(minutes=minutes)
    [event] = rules.go_back(row, POLICY, later, "server errors")
    assert (slower > 30, event.old_rate, event.new_rate) == (True, slower, 30)
    assert row.slow_until == later + HOUR
    # At half the ten minutes count again.
    assert rules.go_back(row, POLICY, later + timedelta(minutes=9), "server errors") == []
    assert row.slow_until == later + HOUR


def test_a_second_limit_in_the_ten_minutes_after_the_first_does_not_count() -> None:
    row = host(rate_per_minute=60, held_per_minute=60)
    assert rules.go_back(row, POLICY, NOW, "HTTP 429", asked_for_less=True)
    later = NOW + timedelta(minutes=9)
    assert rules.go_back(row, POLICY, later, "HTTP 429", asked_for_less=True) == []
    assert rules.rate_in_force(row, POLICY, later) == 48


def test_server_errors_wait_ten_minutes_after_the_owner_sets_a_trial() -> None:
    row = host(rate_per_minute=40, held_per_minute=40)
    rules.go_back(row, POLICY, NOW - timedelta(minutes=20), "HTTP 429", asked_for_less=True)
    rules.set_rate(row, POLICY, NOW, 48)
    assert row.trial_since == NOW
    assert rules.go_back(row, POLICY, NOW + timedelta(minutes=9), "server errors") == []
    assert row.trial_since == NOW


def test_a_host_that_was_slow_before_the_percentage_existed_stays_at_half() -> None:
    row = host(rate_per_minute=60, held_per_minute=60, slow_until=NOW + HOUR)
    assert rules.rate_in_force(row, POLICY, NOW) == 30


def test_signs_do_not_count_in_the_ten_minutes_after_a_change() -> None:
    row = host()
    rules.set_rate(row, POLICY, NOW, 48)
    assert rules.go_back(row, POLICY, NOW + timedelta(minutes=9, seconds=59), "HTTP 429") == []
    assert row.rate_per_minute == 48
    assert kinds(rules.go_back(row, POLICY, NOW + timedelta(minutes=10), "x")) == ["trial_ended"]


def test_a_refusal_closes_the_host_at_any_moment_and_ends_a_trial() -> None:
    row = host()
    rules.set_rate(row, POLICY, NOW, 48)
    events = rules.close(row, POLICY, NOW, "run 52", "a bot check")
    assert kinds(events) == ["trial_ended", "closed"]
    assert (row.closed_at, row.closed_by, row.closed_reason) == (NOW, "run 52", "a bot check")
    assert (row.rate_per_minute, row.trial_since) == (40, None)
    # A second refusal, from a request that was already on its way, changes nothing.
    assert rules.close(row, POLICY, NOW + HOUR, "run 53", "HTTP 403") == []
    assert row.closed_by == "run 52"


def test_a_closed_host_takes_no_rate_and_opens_at_most_at_the_rate_that_held() -> None:
    row = host(rate_per_minute=48, held_per_minute=48, slow_until=NOW + HOUR, slow_percent=80)
    rules.close(row, POLICY, NOW, "run 52", "a bot check")
    with pytest.raises(RateRefusedError, match="closed"):
        rules.set_rate(row, POLICY, NOW, 40)
    with pytest.raises(RateRefusedError, match="at most 48"):
        rules.reopen(row, POLICY, NOW, 49)
    assert row.closed_at == NOW

    [event] = rules.reopen(row, POLICY, NOW + HOUR, 30)
    assert (event.kind, event.new_rate) == (FetchHostEventKind.OPENED, 30)
    assert not any((row.closed_at, row.closed_by, row.closed_reason))
    assert (row.rate_per_minute, row.held_per_minute, row.slow_until) == (30, 30, None)
    assert row.slow_percent is None
    assert row.opened_at == row.changed_at == NOW + HOUR
    with pytest.raises(RateRefusedError, match="at most 37"):  # from here on, trials again
        rules.set_rate(row, POLICY, NOW + HOUR, 48)


def test_an_open_host_cannot_be_opened() -> None:
    with pytest.raises(RateRefusedError, match="not closed"):
        rules.reopen(host(), POLICY, NOW, 30)


def test_a_pause_is_kept_when_a_shorter_one_follows() -> None:
    row = host()
    [event] = rules.pause(row, POLICY, NOW, 1800, "HTTP 503")
    assert event.kind is FetchHostEventKind.PAUSED
    assert "1800s" in event.why
    assert rules.pause(row, POLICY, NOW, 60, "HTTP 503") == []
    assert row.paused_until == NOW + timedelta(seconds=1800)
    assert rules.pause(row, POLICY, NOW, 3600, "HTTP 429") == []  # the same pause, longer
    assert (row.paused_until, row.pause_reason) == (NOW + HOUR, "HTTP 429")


def test_a_pause_counts_also_just_after_a_change_of_rate() -> None:
    """Signs wait ten minutes after a change. What the host asks for does not."""
    row = host(changed_at=NOW)
    assert kinds(rules.pause(row, POLICY, NOW, 1800, "HTTP 429")) == ["paused"]
    assert row.paused_until == NOW + timedelta(seconds=1800)


def test_only_resume_ends_a_pause_and_it_changes_nothing_else() -> None:
    row = host(
        rate_per_minute=48,
        held_per_minute=40,
        trial_since=NOW,
        slow_until=NOW + HOUR,
        paused_until=NOW + HOUR,
        pause_reason="HTTP 503",
        closed_at=NOW,
        closed_by="run 9",
        closed_reason="a bot check",
    )
    [event] = rules.resume(row, POLICY, NOW, seen=NOW + HOUR)
    assert (event.kind, event.old_rate, event.new_rate) == (FetchHostEventKind.RESUMED, 24, 24)
    assert (row.paused_until, row.pause_reason) == (None, None)
    assert (row.rate_per_minute, row.held_per_minute, row.trial_since) == (48, 40, NOW)
    assert (row.slow_until, row.closed_at) == (NOW + HOUR, NOW)


@pytest.mark.parametrize("until", [None, NOW])
def test_a_pause_that_is_not_in_force_cannot_be_ended(until: datetime | None) -> None:
    with pytest.raises(RateRefusedError, match="no pause"):
        rules.resume(host(paused_until=until), POLICY, NOW, seen=until)


@pytest.mark.parametrize("seen", [None, NOW + HOUR])
def test_a_pause_that_got_longer_meanwhile_is_not_ended(seen: datetime | None) -> None:
    """The owner decided about 40 minutes, and the portal has asked for two days since."""
    row = host(paused_until=NOW + 48 * HOUR, pause_reason="HTTP 503")
    with pytest.raises(RateRefusedError, match="longer"):
        rules.resume(row, POLICY, NOW, seen=seen)
    assert row.paused_until == NOW + 48 * HOUR


def test_setting_a_rate_closing_and_opening_end_no_pause() -> None:
    until = NOW + HOUR
    row = host(paused_until=until, pause_reason="HTTP 503")
    rules.set_rate(row, POLICY, NOW, 48)
    assert (row.paused_until, row.pause_reason) == (until, "HTTP 503")
    rules.close(row, POLICY, NOW, "john", "a question to the portal")
    rules.reopen(row, POLICY, NOW, 40)
    assert (row.paused_until, row.pause_reason) == (until, "HTTP 503")


@pytest.mark.parametrize(
    ("requests", "errors", "strain"),
    [(3, 3, True), (2, 2, False), (15, 3, True), (16, 3, False), (400, 79, False), (400, 80, True)],
)
def test_strain_is_three_errors_and_one_in_five(requests: int, errors: int, strain: bool) -> None:
    assert rules.is_strain(requests=requests, errors=errors) is strain


def test_a_trial_holds_after_288_full_slots() -> None:
    row = host(rate_per_minute=48, held_per_minute=40, trial_since=NOW)
    assert rules.hold(row, POLICY, full_slots=287) == []
    [event] = rules.hold(row, POLICY, full_slots=288)
    assert event.kind is FetchHostEventKind.TRIAL_HELD
    assert (row.rate_per_minute, row.held_per_minute, row.trial_since) == (48, 48, None)
    assert rules.hold(row, POLICY, full_slots=289) == []


@pytest.mark.parametrize(("rate", "requests"), [(48, 180), (40, 150), (1, 4), (3, 12)])
def test_a_full_slot_has_three_quarters_of_the_possible_requests(rate: int, requests: int) -> None:
    assert rules.full_slot_requests(rate) == requests

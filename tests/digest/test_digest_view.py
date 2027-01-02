"""What the email says, and that both copies of it say the same."""

import re
from dataclasses import replace
from datetime import datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from typing import TYPE_CHECKING

import pytest

from lawc.db.models import RunKind, RunVerdict
from lawc.digest.commands import lawc
from lawc.digest.facts import (
    AMSTERDAM,
    Alerts,
    Facts,
    GoingOn,
    MissingDocument,
    SourceInfo,
    Why,
    day_before,
)
from lawc.digest.names import has_id, law_of, named
from lawc.digest.problems import RULES, problems
from lawc.digest.render import html, text
from lawc.digest.service import start_of
from lawc.digest.view import State, build, clock

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOUR, SINCE, alert, facts, run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOUR, SINCE, alert, facts, run

V = RunVerdict
SILENT = "Grafana did not answer, so alerts are missing here"


def _lines(found: Facts) -> dict[str, tuple[State, str]]:
    return {line.name: (line.state, line.text) for line in build(found).board}


def test_a_day_with_nothing_to_do_says_so_in_its_subject() -> None:
    email = build(facts(run(1, V.PUBLISHABLE, 4.5)))
    assert email.subject == "[Constanto] Tue 29 Dec: No open problems"
    assert email.covers == "Mon 28 Dec 11:00 to Tue 29 Dec 11:00 CET"
    assert (email.needs, email.others) == ((), ())
    assert [(line.state, line.name, line.text) for line in email.board] == [
        (State.OK, "Dutch laws", "Published 06:30"),
        (State.OK, "Server", "No alerts"),
        (State.NONE, "EU law", "No daily run yet"),
    ]


def test_the_reader_sees_the_products_name_and_the_old_one_only_in_links() -> None:
    email = build(
        facts(
            run(1, V.HELD, 4),
            run(2, V.QUARANTINED, 5, source="eu"),
            alerts=(alert("run held for review", 3), alert("source blocked", 2)),
        )
    )
    assert email.subject.startswith("[Constanto] ")
    for shown in (unescape(html(email)), text(email)):
        assert "Sent by Constanto's daily summary." in shown
        assert "law-collector" not in shown.replace("github.com/johnmathews/law-collector/", "")


def test_what_needs_the_owner_is_counted_and_comes_first() -> None:
    held = [run(number, V.HELD, number * 4) for number in range(1, 6)]
    email = build(facts(*held, run(9, V.QUARANTINED, 3, source="eu", kind=RunKind.MANUAL)))
    assert email.title == "6 problems open, 5 need you"
    assert len(email.needs) == 3 and all(item.red for item in email.needs)
    # The other two are in the list: in red, and in words for who sees no colour.
    assert [item.red for item in email.others] == [True, True, False]
    assert [item.you == "Nothing." for item in email.others] == [False, False, True]
    assert email.others_title == "Also open" and email.solved == ()
    assert text(email).count("Needed from you: Look at its changes, then release it:") == 5
    assert build(facts(held[0])).title == "1 problem needs you"
    assert build(facts(held[0], run(2, V.HELD, 4, source="eu"))).title == (
        "2 problems open, 2 need you"
    )


def test_an_open_problem_is_in_the_subject_also_when_nobody_has_to_act() -> None:
    """The owner read "Nothing needs you" beside three open problems as a contradiction."""
    lost = tuple(
        MissingDocument(source, "a", AT - HOUR, Why.NOT_DELIVERED) for source in ("daily", "eu")
    )
    email = build(facts(run(1, V.PUBLISHABLE, 4), missing=lost))
    assert email.subject == ("[Constanto] Tue 29 Dec: 2 problems open, nothing for you to do")
    assert email.others_title == "Open problems" and email.needs == ()
    assert all(item.you == "Nothing." for item in email.others)
    assert text(email).count("\n  Needed from you: Nothing.\n") == 2
    lines = {line.name: (line.state, line.text) for line in email.board}
    assert lines["Dutch laws"] == (State.OK, "Published 07:00. 1 problem open")
    assert lines["EU law"] == (State.NONE, "No daily run yet. 1 problem open")


def test_what_was_solved_is_apart_from_what_is_open() -> None:
    came = MissingDocument("daily", "a", AT - 30 * HOUR, Why.UNREADABLE, AT - HOUR)
    email = build(facts(run(1, V.PUBLISHABLE, 4), missing=(came,)))
    assert email.title == "No open problems"
    assert (email.needs, email.others) == ((), ())
    (item,) = email.solved
    assert item.solved == "It came in." and not (item.now or item.you or item.commands)
    plain = text(email)
    assert "\nSOLVED\n\nDutch laws: 1 document missing\n" in plain
    assert "How it was solved: It came in." in plain and "Whose fault" not in plain


def test_a_line_of_the_board_that_needs_the_owner_is_red_and_last() -> None:
    email = build(facts(run(1, V.HELD, 28), run(2, V.PUBLISHABLE, 4), run(3, V.HELD, 3)))
    line = email.board[-1]
    assert (line.state, line.name) == (State.ACT, "Dutch laws")
    assert line.text == "Daily run held for review since Mon 07:00, and 1 more"


def test_the_board_says_also_what_went_well_of_a_source_that_needs_the_owner() -> None:
    """The problem is told in full below. That today's run was published is told only here."""
    texts = alert("texts could not be compared", 1, source="daily")
    held = run(1, V.HELD, 3, kind=RunKind.BACKFILL)
    good = run(2, V.PUBLISHABLE, 4)
    going = (GoingOn("daily", RunKind.SCHEDULED, AT - HOUR / 2),)
    for found, said in (
        (facts(good, alerts=(texts,)), "Published 07:00. 1 problem needs you"),
        (facts(good, held, alerts=(texts,)), "Published 07:00. 2 problems open, 2 need you"),
        (
            facts(good, alerts=(texts,), going_on=going),
            "Published 07:00, next run still going since 10:30. 1 problem needs you",
        ),
    ):
        assert _lines(found)["Dutch laws"] == (State.ACT, said)
        assert "could not be compared" in text(build(found))


def test_the_board_does_not_say_published_when_the_daily_run_was_not() -> None:
    texts = alert("texts could not be compared", 1, source="daily")
    for found in (
        facts(run(1, V.PUBLISHABLE, 50), alerts=(texts,)),  # days ago
        facts(run(1, V.PUBLISHABLE, 4, kind=RunKind.BACKFILL), alerts=(texts,)),
        facts(run(1, V.PUBLISHABLE, 4), run(2, V.HELD, 3)),  # a newer one waits
    ):
        state, said = _lines(found)["Dutch laws"]
        assert state is State.ACT and "ublished 0" not in said and " since " in said


def test_a_grafana_that_did_not_answer_never_reads_as_a_quiet_day() -> None:
    quiet = facts(run(1, V.PUBLISHABLE, 4))
    silent = replace(quiet, alerts=Alerts(gap=SILENT))
    email = build(silent)
    assert email.title == "Could not check everything"
    assert "No open problems" not in html(email) + text(email)
    lost = MissingDocument("daily", "a", AT - HOUR, Why.NOT_DELIVERED)
    open_ = build(replace(silent, missing=(lost,)))
    assert open_.title == "Could not check everything, 1 problem open"
    assert _lines(silent)["Server"] == (State.ACT, f"Not known: {SILENT}")
    both = replace(facts(run(1, V.HELD, 4)), alerts=Alerts(gap=SILENT))
    assert build(both).title == "1 problem needs you" and SILENT in text(build(both))


def test_the_server_line_names_what_fires() -> None:
    fires = facts(alerts=(alert("portals not read", 2), alert("agent budget exhausted", 5)))
    state, said = _lines(fires)["Server"]
    assert state is State.ACT
    assert said == "The repair agent's money for this month is spent since 06:00, and 1 more"
    grey = facts(alerts=(alert("repair agent at half of its month's money", 1),))
    assert _lines(grey)["Server"][0] is State.NONE
    assert _lines(facts(alerts=(alert("portals not read", 3, 2),)))["Server"] == (
        State.OK,
        "No alerts now",
    )


@pytest.mark.parametrize(
    ("found", "state", "said"),
    [
        (
            facts(going_on=(GoingOn("daily", RunKind.SCHEDULED, AT - HOUR / 2),)),
            State.NONE,
            "Still going since 10:30",
        ),
        (
            facts(
                run(1, V.PUBLISHABLE, 4),
                going_on=(GoingOn("daily", RunKind.SCHEDULED, AT - HOUR / 2),),
            ),
            State.OK,
            "Published 07:00, next run still going since 10:30",
        ),
        (facts(run(1, V.PUBLISHABLE, 50)), State.NONE, "Last published Sun 27 Dec 09:00"),
        (facts(), State.NONE, "Nothing published yet"),
        (
            facts(run(1, V.PUBLISHABLE, 4, kind=RunKind.BACKFILL), scheduled=frozenset()),
            State.OK,
            "Published 07:00",
        ),
        (
            facts(run(1, V.PUBLISHABLE, 4, kind=RunKind.BACKFILL)),
            State.NONE,
            "Nothing published yet",
        ),
    ],
)
def test_the_board_says_how_a_source_is_now(found: Facts, state: State, said: str) -> None:
    assert _lines(found)["Dutch laws"] == (state, said)


def test_times_are_short_and_never_of_another_day() -> None:
    assert clock(AT - HOUR, AT) == "10:00"
    assert clock(AT - 24 * HOUR, AT) == "Mon 11:00"
    assert clock(AT - 48 * HOUR, AT) == "Sun 27 Dec 11:00"
    assert clock(AT - 170 * 24 * HOUR, AT) == "Sun 12 Jul 11:00"
    assert clock(AT - 400 * 24 * HOUR, AT) == "Mon 24 Nov 2025 11:00"
    when = {
        (began, ended): build(facts(alerts=(alert("portals not read", began, ended),)))
        .solved[0]
        .when
        for began, ended in ((3, 2), (25, 24.5), (26, 3), (50, 20))
        if ended < 24
    }
    assert when == {
        (3, 2): "08:00 to 09:00",
        (26, 3): "Mon 09:00 to Tue 08:00",
        (50, 20): "Sun 27 Dec 09:00 to Mon 15:00",
    }


def test_the_period_names_its_time_zone() -> None:
    summer = datetime(2026, 3, 29, 11, tzinfo=AMSTERDAM)
    changed = replace(facts(), at=summer, since=day_before(summer))
    assert build(changed).covers == "Sat 28 Mar 11:00 CET to Sun 29 Mar 11:00 CEST"


def test_days_without_an_email_are_named() -> None:
    def note(days: int) -> str:
        last = AT.date() - timedelta(days=days)
        found = replace(facts(), since=start_of(AT, last), last_sent=last)
        email = build(found)
        assert (email.note in html(email)) and (email.note in text(email))
        return email.note

    assert build(facts()).note == note(1) == ""
    assert note(2) == "No email was sent on Mon 28 Dec, so this one covers 2 days."
    assert note(3) == "No email was sent from Sun 27 Dec to Mon 28 Dec, so this one covers 3 days."
    assert note(7).endswith("so this one covers 7 days.")
    assert note(20) == (
        "No email was sent since Wed 9 Dec. This one goes back 7 days: what was resolved before "
        "that is not in it."
    )


def test_a_problem_of_a_day_without_an_email_is_told() -> None:
    fired = (alert("portals not read", 40, 39),)
    assert build(facts(alerts=fired)).solved == ()
    since = start_of(AT, AT.date() - timedelta(days=2))
    late = replace(facts(run(1, V.PUBLISHABLE, 30), alerts=fired), since=since)
    assert [item.solved for item in build(late).solved] == ["The alert stopped."]
    # A run of the day before yesterday is not today's good news.
    assert _lines(late)["Dutch laws"] == (State.NONE, "Last published Mon 05:00")


def test_the_day_before_is_the_same_time_when_the_clock_changes() -> None:
    for at, hours in ((datetime(2026, 3, 29, 11, tzinfo=AMSTERDAM), 23), (AT, 24)):
        since = day_before(at)
        assert since.hour == 11
        assert (at.timestamp() - since.timestamp()) / 3600 == hours


class _Page(HTMLParser):
    """The elements of the email, and its words."""

    def __init__(self) -> None:
        super().__init__()
        self.tags: list[tuple[str, dict[str, str | None]]] = []
        self.words: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.words.append(data)


def _busy() -> Facts:
    nasty = MissingDocument("daily", "<img src=x>&'\"", AT - HOUR, Why.NOT_DELIVERED)
    return facts(
        run(1, V.HELD, 4),
        run(2, V.QUARANTINED, 3, source="eu", kind=RunKind.MANUAL),
        missing=(nasty,),
        alerts=(*(alert(rule, 2) for rule in RULES), alert("portals not read", 9, 8)),
    )


def test_the_html_loads_nothing_and_has_no_style_sheet() -> None:
    page = _Page()
    page.feed(html(build(_busy())))
    assert {tag for tag, _ in page.tags} <= {
        *("html", "head", "meta", "title", "body", "h1"),
        *("div", "span", "table", "tr", "td", "code", "a", "b", "ol", "li"),
    }
    assert not any({"src", "background"} & attrs.keys() for _, attrs in page.tags)
    assert {tag for tag, attrs in page.tags if "href" in attrs} <= {"a"}
    assert not re.search(r"url\(|<style|<script|<img", html(build(_busy())))


def test_both_copies_say_the_same() -> None:
    found = _busy()
    email = build(found)
    page = _Page()
    page.feed(html(email))
    words, plain = " ".join(page.words), text(email)
    said = [email.title, email.covers]
    said += [part for line in email.board for part in (line.name, line.text)]
    items = (*email.needs, *email.others, *email.solved)
    for item in items:
        said += [item.title, item.when, *item.wrong, *item.commands]
        if item.solved:
            said.append(item.solved)
        else:
            said += [item.fault, item.because, item.now, item.you, item.other_text, *item.others]
        said += [part for entry in item.entries for part in (entry.name, entry.text)]
    assert len(items) == len(problems(found)) and email.solved
    for part in said:
        assert part in words and part in plain, part
    assert unescape("&lt;img src=x&gt;") in plain


def test_what_is_needed_is_red_and_nothing_is_green() -> None:
    """The owner's choice of 2 January 2027."""
    lost = MissingDocument("eu", "a", AT - HOUR, Why.NOT_DELIVERED)
    page = html(build(facts(run(1, V.HELD, 4), missing=(lost,))))
    answers = re.findall(r"Needed from you</td><td style=\"[^\"]*color:(#\w+);\">(\w+)", page)
    assert answers == [("#b3261e", "Look"), ("#1f7a43", "Nothing")]


def test_the_text_is_900_pixels_wide_at_most() -> None:
    page = html(build(_busy()))
    assert '<div style="max-width:900px;margin:0 auto;">' in page
    assert "{" not in page and "}" not in page  # nothing was left to fill in


def test_more_than_one_line_is_a_numbered_list() -> None:
    def shown(number: int) -> tuple[str, str]:
        missing = tuple(
            MissingDocument("eu", f"doc-{n}", AT - HOUR, Why.NOT_DELIVERED) for n in range(number)
        )
        email = build(facts(missing=missing))
        return html(email), text(email)

    page, plain = shown(1)
    assert "<ol" not in page and "\n  What is wrong: doc-0.\n" in plain
    page, plain = shown(12)
    assert page.count("<li") == 10 and page.index("</ol>") < page.index("And 2 more.")
    assert "\n  What is wrong:\n    1. doc-0.\n    2. doc-1.\n" in plain
    assert "\n    10. doc-9.\n    And 2 more.\n" in plain


ID = "b52403d1-f4aa-11f1-a9c0-01aa75ed71a1"


def _gone(source: str, document: str, number: str | None = None) -> MissingDocument:
    law, language, _ = law_of(source, document)
    called = named(source, law, number)
    return MissingDocument(
        source, document, AT - HOUR, Why.TOO_LARGE, law=law, named=called, language=language
    )


def test_each_document_is_a_link_and_no_id_for_machines_is_to_be_read() -> None:
    """On 1 January 2027 a mail program made links of ids that end in ".nl", to other sites."""
    sources = tuple(SourceInfo(key, key) for key in ("eu_cellar", "nl_bwb", "nl_op"))
    missing = (
        _gone("eu_cellar", f"{ID}.nl"),
        _gone("eu_cellar", f"{ID[:-1]}2.de", "32027R0012"),
        _gone("nl_bwb", "BWBR0030197_2011-07-01_0"),
        _gone("nl_op", "stcrt-2026-46054"),
    )
    closed = run(
        3,
        V.QUARANTINED,
        30,
        source="nl_op",
        kind=RunKind.MANUAL,
        closed=AT - HOUR,
        closed_why=f"{ID}.nl is not needed",
    )
    email = build(facts(closed, missing=missing, sources=sources))
    page = _Page()
    page.feed(html(email))
    links = [str(attrs["href"]) for tag, attrs in page.tags if tag == "a"]
    assert links == [
        f"https://eur-lex.europa.eu/legal-content/EN/ALL/?uri=CELLAR:{ID}",
        "https://eur-lex.europa.eu/legal-content/EN/ALL/?uri=CELEX:32027R0012",
        "https://wetten.overheid.nl/BWBR0030197",
        "https://zoek.officielebekendmakingen.nl/stcrt-2026-46054.html",
    ]
    plain = text(email)
    for read in (email.subject, " ".join(page.words), plain):
        assert not has_id(read)
    assert "a document without a number is not needed" in plain
    assert [link for link in links if re.search(rf"\n +{re.escape(link)}\n", plain)] == links[1:]
    assert re.search(r"\n    \d\. An EU document without a number\.\n", plain)


def test_an_id_in_the_name_of_an_alert_is_not_to_be_read() -> None:
    """Anyone can name a rule in Grafana, and its name is a title and a line of the board."""
    email = build(facts(alerts=(alert(f"lost {ID}", 4),)))
    (item,) = email.needs + email.others
    assert "a document without a number" in item.title
    assert any("a document without a number" in line.text for line in email.board)
    assert not has_id(text(email)) and not has_id(html(email))


def test_the_text_marks_the_board_without_colours() -> None:
    plain = text(build(facts(run(1, V.HELD, 4))))
    assert plain.startswith(
        "1 problem needs you\nMon 28 Dec 11:00 to Tue 29 Dec 11:00 CET\n\nok  Server "
    )
    assert "\n--  EU law " in plain and "\n!!  Dutch laws " in plain
    assert "\n\nDutch laws: daily run held for review\n  since 07:00\n  What is wrong: " in plain
    assert f"\n    {lawc('release', '1')}\n" in plain


def test_the_period_is_a_day() -> None:
    assert timedelta(days=1) == AT - SINCE

"""Every command in the email works as typed: the runbook has its shape, and `lawc` takes it."""

import re
import shlex
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from lawc import cli
from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.commands import (
    COMPOSE,
    WHERE,
    backfill,
    close,
    correct,
    lawc,
    on_the_server,
    reread,
)
from lawc.digest.facts import SOME, AlertFact, ClosedPortal, Facts, IncidentFact, MissedRun
from lawc.digest.problems import RULES, SERVER_RULES, problems
from lawc.digest.render import html, text
from lawc.digest.view import build
from lawc.pipeline.batch import OverFirstBatch

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOST, HOUR, facts, run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOST, HOUR, facts, run

REPO = Path(__file__).resolve().parents[2]
V, K = RunVerdict, RunKind
AGAIN = "daily --route events --from 2020-01-01 --to 2020-12-31"


def _runbook() -> str:
    """Section 2 of the runbook, with each command on one line."""
    whole = (REPO / "docs" / "operations.md").read_text(encoding="utf-8")
    section = whole[whole.index("\n## 2. ") : whole.index("\n## 3. ")]
    section = re.sub(r" \\\n\s+", " ", section)
    # The email's commands have no container name: a second try with the same one is refused.
    return re.sub(r" --name \S+", "", section)


def test_the_shapes_are_those_of_the_runbook() -> None:
    runbook = _runbook()
    assert backfill("<source> --from <DATE> --to <DATE>") in runbook
    assert lawc("runs", "cancel") in runbook and lawc("runs", "close") in runbook
    for whole in (True, False):
        assert (
            reread("SOURCE", 0, whole=whole)
            .replace("SOURCE", "<source>")
            .replace("--run 0", "--run <run id>")
            in runbook
        )
    assert correct("SOURCE").replace("SOURCE", "<source>") in runbook


def _every_day() -> list[Facts]:
    """Days that hold, together, every command that the email can have."""
    fired = tuple(
        AlertFact(name, {"source": "daily", "role": "worker"} | more, AT - HOUR, None)
        for name in RULES | SERVER_RULES
        for more in ({}, {"portal": HOST})
    )
    killed = {"kind": K.BACKFILL, "status": RunStatus.FAILED}
    states = (IncidentState.UNHEALED, IncidentState.FIX_PROPOSED, IncidentState.OPEN)
    return [
        facts(alerts=fired),
        facts(run(1, V.HELD, 9), run(2, V.QUARANTINED, 4)),
        facts(run(1, V.HELD, 9, reason=OverFirstBatch("daily", 1, 201, 200, None).reason)),
        facts(run(1, V.BLOCKED, 9), closed=(ClosedPortal(HOST, AT - 9 * HOUR),)),
        facts(closed=(ClosedPortal(HOST, AT - 9 * HOUR),)),
        facts(run(1, None, 9, **killed), run(2, None, 8, **killed)),
        facts(run(1, V.QUARANTINED, 9, kind=K.BACKFILL, again=AGAIN)),
        facts(run(1, V.QUARANTINED, 9, kind=K.BACKFILL, again=f"daily --route x --works {SOME}")),
        facts(run(1, V.QUARANTINED, 9, kind=K.BACKFILL, corrects=True)),
        facts(run(2, V.QUARANTINED, 9, kind=K.BACKFILL, rereads=1, whole=True)),
        facts(missed=(MissedRun("daily", AT - 9 * HOUR, None),)),
        *(
            facts(
                incidents=(IncidentFact("k", "daily", state, 1, 1, AT - HOUR),),
                healer_enabled=False,
            )
            for state in states
        ),
    ]


def _all_commands() -> set[str]:
    return {
        command
        for day in _every_day()
        for problem in problems(day)
        for command in (*problem.command.splitlines(), *problem.other.splitlines())
    }


def test_every_command_is_a_link_or_is_typed_on_the_server() -> None:
    commands = _all_commands()
    assert len(commands) > 15
    for command in commands:
        assert on_the_server(command) or command.startswith("https://github.com/"), command


def test_lawc_takes_every_command() -> None:
    parser = cli._parser()
    taken: set[str] = set()
    for command in filter(on_the_server, _all_commands()):
        words = shlex.split(command.removeprefix(f"{COMPOSE} "))
        if words[0] not in {"exec", "run"}:
            assert words[0] in {"logs", "ps"}
            continue
        start = words.index("lawc") if words[0] == "exec" else words.index("worker")
        # A day of its own stands for the ones that the owner has to fill in.
        args = parser.parse_args([w.replace("DATE", "2026-12-01") for w in words[start + 1 :]])
        taken.add(args.command)
    assert taken >= {"release", "runs", "rates", "run", "backfill", "reparse", "discover", "agent"}


@pytest.mark.parametrize("what", ["--open", "--unknown"])
def test_texts_are_compared_in_a_container_of_their_own(what: str) -> None:
    """In the worker it would share the memory of a run. The email, the alert and the docs give one
    and the same command."""
    typed = lawc("check-texts", "SOURCE", what)
    assert typed == f"{COMPOSE} run --rm --name lawc-check-texts worker check-texts SOURCE {what}"
    alerts = (REPO / "deploy" / "grafana" / "alerts" / "health.json").read_text(encoding="utf-8")
    assert f"`{typed.replace('SOURCE', '{{ $labels.source }}')}`" in alerts
    health = (REPO / "docs" / "health.md").read_text(encoding="utf-8")
    assert f"`{typed.replace('SOURCE', '<source>')}`" in health
    whole = (REPO / "docs" / "operations.md").read_text(encoding="utf-8")
    assert typed.replace("SOURCE", "eu_cellar") in re.sub(r" \\\n\s+", " ", whole)
    rules = (
        "text differs from its file",
        "texts could not be compared",
        "unknown names in the files",
    )
    fired = tuple(
        AlertFact(f"law-collector: {rule}", {"source": "SOURCE"}, AT - HOUR, None) for rule in rules
    )
    assert typed in {problem.command for problem in problems(facts(alerts=fired))}


def test_nothing_says_to_compare_texts_in_the_worker() -> None:
    files = [*(REPO / "docs").rglob("*.md"), *(REPO / "deploy").rglob("*.json")]
    for path in files:
        text = re.sub(r" \\\n\s+", " ", path.read_text(encoding="utf-8"))
        assert not re.search(r"exec (-\S+ )*worker lawc check-texts", text), path


def test_what_comes_from_outside_cannot_add_a_command() -> None:
    assert lawc("rates", "show", "x; reboot").endswith("rates show 'x; reboot'")


def test_the_email_says_where_to_type() -> None:
    needing = build(facts(run(1, V.HELD, 4)))
    assert needing.where == WHERE
    assert f"FOR YOU TO DO\n{WHERE}\n\n" in text(needing) and html(needing).count("in the app") == 1
    assert build(facts(run(1, V.PUBLISHABLE, 4))).where == ""
    link = facts(alerts=(AlertFact("law-collector: start stands still", {}, AT - HOUR, None),))
    assert build(link).where == ""  # a link opens anywhere


def test_a_command_is_copied_in_one_piece() -> None:
    killed = {"kind": K.BACKFILL, "status": RunStatus.FAILED}
    email = build(facts(run(1, None, 9, **killed), run(2, None, 8, **killed)))
    for number in "12":
        command = lawc("runs", "cancel", number)
        assert f"\n    {command}\n" in text(email)
        assert f">{command}</code>" in html(email)


def test_both_choices_are_in_both_copies() -> None:
    email = build(facts(run(1, V.HELD, 4)))
    closing = close(1)
    assert f"\n    If nobody needs it:\n    {closing}\n" in text(email)
    assert ">If nobody needs it:</div>" in html(email) and "runs close 1" in html(email)
    ended = build(facts(run(1, V.HELD, 40, closed=AT - HOUR, closed_why="a <trial>")))
    assert ended.solved[0].solved.startswith("You closed it.") and "runs close" not in text(ended)
    assert "Your reason: a &lt;trial&gt;" in html(ended)

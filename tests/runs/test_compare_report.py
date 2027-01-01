"""The commands that `lawc compare` prints, whatever the source's names and errors hold."""

import shlex
from datetime import UTC, datetime

from lawc import cli
from lawc.runs.compare import Comparison, Item, State, report

FALSE_COMMAND = "x\nlawc backfill eu_cellar --route sparql --works $(id)\r\x1b[2K"


def test_a_name_or_an_error_of_the_source_cannot_pose_as_a_command() -> None:
    result = Comparison("eu_cellar", "all", datetime(2026, 12, 28, tzinfo=UTC))
    result.items = [
        Item(State.MISSING, "a work; id", "nl", FALSE_COMMAND, FALSE_COMMAND),
        Item(State.MISSING, FALSE_COMMAND, "nl", "", ""),
        Item(State.NO_DOCUMENT, "b", "", FALSE_COMMAND, FALSE_COMMAND),
    ]
    result.problems = [FALSE_COMMAND]
    printed = "\n".join(report(result, ("sparql", 100)))
    assert all(char.isprintable() or char in "\t\n" for char in printed)
    [command] = [line for line in printed.splitlines() if line.startswith("lawc")]
    args = cli._parser().parse_args(shlex.split(command)[1:])
    assert (args.command, args.source, args.route) == ("backfill", "eu_cellar", "sparql")
    assert args.works == ["a work; id"]
    assert "in no command, for the characters in their id: 1 works" in printed

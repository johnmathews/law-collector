"""The commands in the daily email, as they are typed on the server (docs/operations.md section 2).

They are made here and nowhere else. The email says where to type them; no host and no path is in
it. A test compares these shapes with the runbook, and every command with the parser of `lawc`.
"""

import shlex

COMPOSE = "docker compose -f compose.prod.yml"
WHERE = "Type the commands on the server, in the app's folder."


APART = {"check-texts": "lawc-check-texts"}
"""The commands that would share the memory of a run in the worker. Each has a container of its own,
with a name, so that only one goes at a time. `--rm` frees the name when it ends."""


def lawc(*words: str) -> str:
    """A command that ends in seconds, in the worker that runs; or one of `APART`."""
    if name := APART.get(words[0]):
        return f"{COMPOSE} run --rm --name {name} worker {shlex.join(words)}"
    return f"{COMPOSE} exec worker lawc {shlex.join(words)}"


def backfill(arguments: str) -> str:
    """A run of hours, in a container of its own: a deploy stops one in the worker. It has no name,
    since a container that ended keeps its name and a second try would be refused."""
    return f"{COMPOSE} run --detach worker backfill {arguments}"


def copy(source: str, *, goes_on_from: int | None = None) -> str:
    """A first copy of a source that only keeps daily copies. It can take days, and the worker
    makes one run at a time: so beside it."""
    words = ["run", source, *(["--reuse-run", str(goes_on_from)] if goes_on_from else [])]
    return f"{COMPOSE} run --detach worker {shlex.join(words)}"


def correct(source: str) -> str:
    """A correction of the documents that `documents.txt` names."""
    return (
        f'{COMPOSE} run --rm -v "$PWD/documents.txt:/documents.txt:ro" '
        f"worker reparse {shlex.quote(source)} --expressions /documents.txt"
    )


def reread(source: str, run_id: int, *, whole: bool) -> str:
    """Reads the stored files of a run again: all of them, or only those that could not be read."""
    words = ["reparse", source, "--run", str(run_id), *(["--all"] if whole else [])]
    return f"{COMPOSE} run --rm worker {shlex.join(words)}"


def close(run_id: int) -> str:
    """Says that nobody needs the work of a run that was not published."""
    return lawc("runs", "close", str(run_id), "--reason", "not needed")


def on_the_server(command: str) -> bool:
    """False for a link."""
    return command.startswith(COMPOSE)

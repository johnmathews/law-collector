"""The `lawc` command line, also the image's entry point (`python -m lawc <command>`).

Processes:
    lawc api                     the HTTP API (docs/api.md)
    lawc worker                  the procrastinate worker: scheduled and queued runs

API keys and description (docs/api.md §9):
    lawc keys create --owner WHO [--label TEXT] [--quota N]
                                 issue a key; it is printed once, on stdout
    lawc keys list               every key: prefix, owner, quota, revoked, last used
    lawc keys revoke <prefix>    revoke a key at once
    lawc keys demo               seed the local demo key (only with LAWC_ENV=local set)
    lawc openapi [--output FILE] write the API's OpenAPI description

Accounts for the web app (docs/web-app.md §2):
    lawc accounts create --email E [--username U] [--display-name N] [--password-stdin]
                                 create an account; the password is read from a prompt
                                 (twice) or one line of stdin, never from an argument
    lawc accounts set-password --email E [--password-stdin]
                                 set a new password; the account's sessions end
    lawc accounts disable --email E
                                 refuse its sign-in and end its sessions
    lawc accounts list           every account: email, name, created, disabled, keys
    lawc accounts demo           seed the local demo account (only with LAWC_ENV=local set)
    lawc accounts prune [--batch N]
                                 delete sign-in attempts past the throttling window and
                                 dead sessions, N rows a transaction (default 1000)

Sources:
    lawc sources                 list the registered sources and their schedules
    lawc run <source>            run a source now, in this process (or --defer to queue it)
    lawc run <source> --reuse-run N
                                 for a source that only keeps daily copies: go on from run N,
                                 and ask only for what it has no answer to
                                 (docs/collectors.md §6.6)
    lawc read-copies <source> [--day DATE] [--skip-earlier] [--works ID [ID ...]]
                                 read the oldest copy that is not read yet, or that of a day,
                                 with no request to the source, and publish it as any run;
                                 with --works only those documents of it, for the first
                                 batch of a new source (docs/collectors.md §6.7)
    lawc backfill <source> --route R --works ID [ID ...]
                                 collect only the works named by id (eu_cellar, nl_op)
    lawc backfill <source> --from DATE --to DATE [--route R] [--reuse-run N]
                                 collect a window; with --reuse-run, a backfill that died
                                 again, from the files it stored (docs/collectors.md §6.3)
    lawc discover <source> --date DATE
    lawc count <source> [--route R ...] [--from DATE --to DATE]
                                 count the works a backfill's routes would read, and
                                 estimate its documents and days; collects nothing
    lawc compare <source> --route R [--record [--remove-dropped DOCUMENT ...] [--dry-run]]
                                 compare a route's list with the published documents:
                                 what is missing, what is gone and why, and what cannot
                                 be collected; collects nothing (docs/collectors.md §8).
                                 --record writes down what is missing, for the API
    lawc release <run_id>        publish a run the pipeline held for review, and heal the
                                 source's open incident (docs/operations.md §2)
    lawc batch release <source> --run N --by WHO --why TEXT
                                 record that the owner released the first batch of a new
                                 source, so that it may have more than 200 documents; only
                                 the owner gives the word for it (docs/operations.md §2.5)
    lawc batch show <source> [--json]
                                 the documents of that batch by name, each with its link, one
                                 a line, for whoever checks them (docs/operations.md §2.5)
    lawc publish <run_id>        publish again a run whose publish died (docs/pipeline.md §8)
    lawc reparse <source> --expressions FILE
                                 read published documents again from their stored raw
                                 files, with no request to the source, as a new run that
                                 is always held (docs/collectors.md §6.4)
    lawc reparse <source> --run N [--all]
                                 re-parse a backfill's parse failures from the stored raw
                                 files, with no request to the source, as a new run; with
                                 --all, every document of a quarantined backfill
                                 (docs/collectors.md §6.1)
    lawc check-texts <source> <document> [...] | --open
                                 compare published texts with their stored files a second
                                 time, and write down which differ (docs/health.md §9)
    lawc check-texts <source> <document> --right --by WHO --why TEXT
                                 our text is right, although it differs from the file
    lawc rates                   how fast each portal is asked, and its ceiling
    lawc rates show <host> [--last N]
                                 what the portal answered at each rate, its problems, and
                                 every change
    lawc rates set <host> <rate> | close <host> | open <host> --rate N | resume <host>
               | note <host>
                                 change it while runs collect; each asks --by and --why
                                 (docs/operations.md §2)
    lawc agent list [--last N]   the repair agent's sessions, with outcome and cost
    lawc agent show <session> [--full] [--patch]
                                 one session: its outcome, its cost and every step
                                 (docs/repair-agent.md §7.1)
    lawc digest preview [--at TIME] --out DIR
                                 write the daily email to two files, and send nothing
                                 (docs/daily-email.md §8)
    lawc notes add <source> <about> --who NAME --what TEXT [--live TIME] [--dry-run]
                                 say in the daily email who repairs an open problem, and
                                 when that goes live (docs/daily-email.md §2.3)
    lawc notes list              every note, and whether the email shows it now
    lawc notes remove <source> <about>
                                 take a note away
    lawc runs cancel <run_id> [--reason TEXT]
                                 mark a run stopped by hand `cancelled`, so nothing
                                 publishes it (docs/operations.md §2)
    lawc runs close <run_id> --reason TEXT
                                 say that nobody needs a run that was not published, so the
                                 daily email leaves it out (docs/operations.md §2)
    lawc replay <source>         re-parse the golden fixtures and compare every field
    lawc new-source <name>       scaffold a source package from the template

`run`, `backfill`, `read-copies` and `reparse` go through the pipeline: the run is staged, judged
and published only if publishable (docs/pipeline.md). A `run` of a source that only keeps copies
publishes nothing.

Exit codes: 0 success (for a run: published, held for review, or a complete copy); 1 a
failed or quarantined run, a copy that is not complete, a replay mismatch, a discovery or
count that broke off, a comparison that is incomplete, a text that `check-texts` did not
find right, a release that could not publish (or published, but whose source's incident
could not be healed), an OpenAPI description that could not be built, or a `runs cancel` or
`runs close` refused because the source's run lock is held (the run or its publish is still
going); 2 a usage error (an unknown source, run id or key prefix, a bad argument, a route
that cannot count or be compared or that is for backfill only in `lawc run`, a run that is
not held or that a new source's first batch has no room for, a `batch release` that is
refused, a run already judged for `runs cancel`, a published one for `runs close`, a
`check-texts --right` with nothing open, a run `reparse` or `--reuse-run` refuses, a copy
`read-copies` refuses, a note that the daily email would not show, a backfill of a source
that only keeps copies, `keys demo` without LAWC_ENV=local, an account command refused: a
taken email, an unknown one, a password too short or typed differently twice, `accounts demo`
without LAWC_ENV=local); 3 the source is
busy (a run is in progress or already queued); 143 `run`, `backfill` or `compare` was
stopped by SIGTERM.
"""

import argparse
import asyncio
import getpass
import json
import logging
import os
import signal
import sys
from collections.abc import Coroutine, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, cast

import httpx2
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import __version__
from lawc.accounts.demo import ensure_demo_account
from lawc.accounts.service import (
    PRUNE_BATCH,
    AccountExistsError,
    UnknownAccountError,
    create_account,
    disable_account,
    list_accounts,
    prune,
    set_password,
)
from lawc.api.app import export_openapi
from lawc.api.auth import (
    DEMO_API_KEY,
    DEMO_PREFIX,
    create_key,
    demo_key_refusal,
    ensure_demo_key,
    list_keys,
    revoke_key,
)
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import (
    CollectorError,
    ComparesWorks,
    CountsWorks,
    DocRefKind,
    SourceHttp,
    UnknownRouteError,
)
from lawc.collectors.registry import RegisteredSource, Registry, RegistryError, UnknownSourceError
from lawc.collectors.scaffold import ScaffoldError, scaffold_source
from lawc.config import Settings, get_settings
from lawc.db.models import Run, RunKind, RunVerdict, Source
from lawc.db.session import create_engine, create_session_factory
from lawc.digest.cli import add_notes_parser, run_digest, run_notes
from lawc.digest.cli import add_parser as add_digest_parser
from lawc.fetch import Clock, Fetcher, FetchError
from lawc.fetch.errors import PortalKeyError
from lawc.fetch.keys import portal_keys
from lawc.fetch.shared import is_answer
from lawc.healer.agent_cli import add_parser as add_agent_parser
from lawc.healer.agent_cli import run_agent
from lawc.healer.incidents import IncidentRecord, IncidentTracker, SqlIncidentStore
from lawc.health.causes import cause
from lawc.health.checks import Check
from lawc.health.known_again import shortfall
from lawc.health.triage import TriageDecision
from lawc.logging import configure_logging
from lawc.pipeline import (
    PublishFailedError,
    ReleaseRefusedError,
    default_verdict_provider,
    release_run,
    run_pipeline,
)
from lawc.pipeline.errors import one_line
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.service import republish_run
from lawc.pipeline.staging import staging_retention
from lawc.roles import run_api
from lawc.runs.batch_release import BatchReleaseRefusedError, release_batch, show_batch
from lawc.runs.cancel import (
    Cancelled,
    CancelRefusedError,
    RunCancelledError,
    UnknownRunError,
    cancel_run,
)
from lawc.runs.check_texts import add_check_texts, run_check_texts
from lawc.runs.close import Closed, CloseRefusedError, close_run
from lawc.runs.collect_only import collect, no_backfill
from lawc.runs.compare import NothingCollectedError, Recording, compare_route
from lawc.runs.compare import report as comparison_report
from lawc.runs.copies import COPIES, what_to_do
from lawc.runs.correct import correct_expressions
from lawc.runs.jobs import conninfo_from_url, create_app, defer_run
from lawc.runs.locking import SourceBusyError
from lawc.runs.rates_cli import add_parser as add_rates_parser
from lawc.runs.rates_cli import command_pace, run_rates
from lawc.runs.read_copies import read_copy
from lawc.runs.reparse import reparse_run
from lawc.runs.replay import FixtureError, format_report, replay_source
from lawc.runs.reuse import rerun_reusing
from lawc.runs.service import RunEnvironment, RunOutcome, check_arguments
from lawc.runs.worker import run_worker

log = logging.getLogger("lawc.cli")

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_BUSY = 0, 1, 2, 3
EXIT_STOPPED = 128 + signal.SIGTERM  # as a shell reports a process that SIGTERM ended
ONBOARDING = "docs/sources/README.md"


def load_registry() -> Registry:
    """Every source package under lawc.collectors (tests replace this)."""
    return Registry.discover()


def open_environment(settings: Settings) -> RunEnvironment:
    """Postgres and Garage from the settings (tests replace this)."""
    return RunEnvironment.from_settings(settings)


def discovery_clock() -> Clock | None:
    """The clock `lawc discover` and `lawc count` pace and back off on: None is real time,
    with the shared pace (tests replace this, so a retry never waits)."""
    return None


def discovery_transport() -> httpx2.AsyncBaseTransport | None:
    """The transport `lawc discover` and `lawc count` fetch through: None is the network
    (tests replace this)."""
    return None


# --- argument types ---------------------------------------------------------------- #


def _aware(value: str) -> datetime:
    """A date (midnight UTC) or an ISO date-time with a timezone."""
    try:
        if len(value) == 10:
            return datetime.combine(date.fromisoformat(value), time(), tzinfo=UTC)
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error
    if parsed.tzinfo is None:
        msg = f"{value!r} has no timezone; add one (2026-12-01T00:00:00+00:00) or give a date"
        raise argparse.ArgumentTypeError(msg)
    return parsed


def _said(value: str) -> str:
    """Some words, not only spaces."""
    if not (words := value.strip()):
        raise argparse.ArgumentTypeError("say why, in a few words")
    return words


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _quota(value: str) -> int:
    """A daily quota: a whole number of requests, at least 1."""
    try:
        quota = int(value)
    except ValueError as error:
        msg = f"{value!r} is not a whole number of requests"
        raise argparse.ArgumentTypeError(msg) from error
    if quota < 1:
        msg = f"a quota must be at least 1 request a day, not {quota}"
        raise argparse.ArgumentTypeError(msg)
    return quota


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lawc",
        description="law-collector: run its processes and work with its sources.",
    )
    parser.add_argument("--version", action="version", version=f"lawc {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    commands.add_parser("api", help="serve the HTTP API")
    commands.add_parser("worker", help="run scheduled and queued jobs until stopped")
    commands.add_parser("sources", help="list the registered sources")

    run = commands.add_parser("run", help="run a source now")
    run.add_argument("source")
    run.add_argument("--since", type=_aware, help="discover changes since (default: automatic)")
    run.add_argument("--route", help="a route from the collector's routes() (default: primary)")
    run.add_argument("--defer", action="store_true", help="queue it for the worker instead")
    run.add_argument(
        "--reuse-run",
        type=int,
        metavar="N",
        help="for a source that only keeps daily copies: go on from run N, whose copy is not "
        "complete, and ask only for what it has no answer to; runs in this process "
        "(docs/collectors.md §6.6)",
    )

    copies = commands.add_parser(
        "read-copies",
        help="read a day's copies of a source with its reader and publish them; asks the source "
        "nothing",
    )
    copies.add_argument("source")
    copies.add_argument(
        "--day",
        type=_date,
        metavar="DATE",
        help="the day of the copy, in the source's time zone (default: the oldest not read yet)",
    )
    copies.add_argument(
        "--skip-earlier",
        action="store_true",
        help="leave the copies before that day unread for good",
    )
    copies.add_argument(
        "--works",
        nargs="+",
        action="extend",
        metavar="ID",
        help="read only these documents of the copy, by their ids in the source: the first batch "
        "of a new source. The copy does not count as read, and is read whole after the release",
    )

    backfill = commands.add_parser("backfill", help="collect a source's history for a window")
    backfill.add_argument("source")
    backfill.add_argument("--from", dest="start", type=_date, metavar="DATE")
    backfill.add_argument("--to", dest="end", type=_date, metavar="DATE")
    backfill.add_argument(
        "--works",
        nargs="+",
        action="extend",  # argparse would keep the last of two lists only
        metavar="ID",
        help="collect only these works, by their ids in the source, in place of --from and "
        "--to; needs --route, and runs in this process (eu_cellar's sparql or nl_op's sru, at "
        "most 100)",
    )
    backfill.add_argument(
        "--route",
        help="a backfill route; `lawc sources` lists each source's routes "
        "(default: the source's own backfill route); some routes ignore the window, such "
        "as eu_cellar's in-force routes: give them one day; end eu_cellar's "
        "sparql-oj-by-date window yesterday (docs/sources/eu-cellar.md)",
    )
    backfill.add_argument("--defer", action="store_true", help="queue it for the worker instead")
    backfill.add_argument(
        "--reuse-run",
        type=int,
        metavar="N",
        help="take the files of unmodified documents from backfill N, which did not finish "
        "(killed, cancelled or failed), and ask the source for the rest only; needs --route, "
        "the one N went through, and runs in this process (docs/collectors.md §6.3)",
    )

    discover = commands.add_parser(
        "discover", help="list what a source's discovery finds for a day; fetches no document"
    )
    discover.add_argument("source")
    discover.add_argument(
        "--date",
        dest="day",
        type=_date,
        required=True,
        metavar="DATE",
        help="discover changes since the start of this day (UTC), up to now",
    )
    discover.add_argument(
        "--route", help="a route from the collector's routes() (default: primary)"
    )

    count = commands.add_parser(
        "count",
        help="count the works a backfill's routes would read; estimate documents and days",
    )
    count.add_argument("source")
    count.add_argument(
        "--route",
        dest="routes",
        action="append",
        metavar="R",
        help="a route that can count, again for more (default: every one, with their "
        "overlap and distinct total)",
    )
    today = datetime.now(UTC).date()
    count.add_argument("--from", dest="start", type=_date, default=today, metavar="DATE")
    count.add_argument(
        "--to",
        dest="end",
        type=_date,
        default=today,
        metavar="DATE",
        help="the window, as the backfill would take it (default: today, for both)",
    )

    compare = commands.add_parser(
        "compare",
        help="compare a route's list with what is published; collects nothing",
    )
    compare.add_argument("source")
    compare.add_argument(
        "--route",
        required=True,
        metavar="R",
        help="a route that lists what the source holds now, such as eu_cellar's in-force routes",
    )
    compare.add_argument(
        "--record",
        action="store_true",
        help="write down what is missing, so the API says that a newer version exists",
    )
    compare.add_argument(
        "--remove-dropped",
        nargs="+",
        default=(),
        metavar="DOCUMENT",
        help="with --record: remove the notices of these documents, which an earlier comparison "
        "named as `dropped`, when the source still does not offer them",
    )
    compare.add_argument(
        "--dry-run", action="store_true", help="with --record: print what it would write"
    )

    release = commands.add_parser("release", help="publish a run held for review")
    release.add_argument("run_id", type=int, help="the held run's id (`lawc run` prints it)")
    release.add_argument("--reason", help="why it is released, kept in the run's verdict_reason")

    batch = commands.add_parser("batch", help="the first batch of a new source")
    batch_commands = batch.add_subparsers(dest="batch_command", required=True)
    about = (
        "record that the owner has released the first batch of a new source, which ends its limit "
        "of documents. Only the owner gives the word for it, after the checks in "
        "docs/operations.md section 2.5"
    )
    batch_release = batch_commands.add_parser("release", help=about, description=about)
    batch_release.add_argument("source")
    batch_release.add_argument(
        "--run",
        dest="run_id",
        type=int,
        required=True,
        metavar="N",
        help="the run that published the batch",
    )
    batch_release.add_argument("--by", required=True, metavar="WHO", help="who released it")
    batch_release.add_argument(
        "--why", required=True, metavar="TEXT", help="what was checked, and how it came out"
    )
    about = "list the documents of a first batch that is not released, by name and with a link"
    batch_show = batch_commands.add_parser("show", help=about, description=about)
    batch_show.add_argument("source")
    batch_show.add_argument("--json", action="store_true", help="as JSON, for a program")

    publish = commands.add_parser("publish", help="publish again a run whose publish died")
    publish.add_argument("run_id", type=int, help="the run's id: succeeded, with no verdict")

    reparse = commands.add_parser(
        "reparse",
        help="re-parse a backfill's parse failures, or published documents, from the stored "
        "raw files, with no request to the source, as a new run",
    )
    reparse.add_argument("source")
    what = reparse.add_mutually_exclusive_group(required=True)
    what.add_argument(
        "--run",
        dest="run_id",
        type=int,
        metavar="N",
        help="the finished backfill whose parse failures to re-parse",
    )
    what.add_argument(
        "--expressions",
        metavar="FILE",
        help="read these published documents again: one `expression.native_id` a line, or - "
        "for standard input; the run is always held for `lawc release` (eu_cellar, nl_op)",
    )
    reparse.add_argument(
        "--all",
        dest="all_documents",
        action="store_true",
        help="re-read every document of the quarantined backfill N from storage (its "
        "staged documents and its parse failures), not only its failures",
    )

    add_check_texts(commands)

    runs = commands.add_parser("runs", help="manage runs")
    run_commands = runs.add_subparsers(dest="runs_command", required=True)
    cancel = run_commands.add_parser(
        "cancel",
        help="mark a run stopped by hand cancelled, so nothing publishes it; refused while "
        "the source's run lock is held",
    )
    cancel.add_argument("run_id", type=int, help="the run's id (`lawc run` prints it)")
    cancel.add_argument("--reason", help="why it is cancelled, kept in run.stats")
    close = run_commands.add_parser(
        "close",
        help="say that nobody needs a run that was not published, so the daily email leaves it "
        "out; changes nothing else, and is refused while the source's run lock is held",
    )
    close.add_argument("run_id", type=int, help="the run's id (`lawc run` prints it)")
    close.add_argument(
        "--reason", required=True, type=_said, help="why nobody needs it, kept in run.stats"
    )

    replay = commands.add_parser("replay", help="re-parse golden fixtures and compare values")
    replay.add_argument("source")
    replay.add_argument(
        "--update",
        action="store_true",
        help="rewrite the expected files from the current parser (review the diff!)",
    )
    replay.add_argument("--case", action="append", help="only this fixture (repeatable)")

    new_source = commands.add_parser("new-source", help="scaffold a source package")
    new_source.add_argument("name", help="the source key, such as nl_bwb")
    new_source.add_argument("--dest", type=Path, help="parent directory (default: lawc/collectors)")

    add_rates_parser(commands)
    add_agent_parser(commands)
    add_digest_parser(commands)
    add_notes_parser(commands)
    keys = commands.add_parser("keys", help="issue, list and revoke API keys")
    key_commands = keys.add_subparsers(dest="keys_command", required=True)
    create = key_commands.add_parser("create", help="issue a key; it is printed once")
    create.add_argument("--owner", required=True, help="who the key is for: a name or an email")
    create.add_argument("--label", help="what the key is for, such as `ci` or `laptop`")
    create.add_argument(
        "--quota",
        type=_quota,
        help="counted requests per UTC day (default: LAWC_API_DEFAULT_DAILY_QUOTA)",
    )
    key_commands.add_parser("list", help="list every key, without its secret")
    revoke = key_commands.add_parser("revoke", help="revoke a key at once")
    revoke.add_argument("prefix", help="the key's prefix: the 12 characters after `lawc_`")
    key_commands.add_parser(
        "demo", help="seed the local demo key and print it (only with LAWC_ENV=local set)"
    )

    accounts = commands.add_parser("accounts", help="create and manage web app accounts")
    account_commands = accounts.add_subparsers(dest="accounts_command", required=True)
    create_account_ = account_commands.add_parser(
        "create", help="create an account; the password is read from a prompt"
    )
    create_account_.add_argument("--email", required=True, help="the sign-in email")
    create_account_.add_argument("--username", help="an optional unique short name")
    create_account_.add_argument("--display-name", help="the name the web app shows")
    create_account_.add_argument(
        "--password-stdin", action="store_true", help="read the password from one line of stdin"
    )
    set_password_ = account_commands.add_parser(
        "set-password", help="set a new password; the account's sessions end"
    )
    set_password_.add_argument("--email", required=True)
    set_password_.add_argument(
        "--password-stdin", action="store_true", help="read the password from one line of stdin"
    )
    disable = account_commands.add_parser(
        "disable", help="refuse the account's sign-in and end its sessions"
    )
    disable.add_argument("--email", required=True)
    account_commands.add_parser("list", help="list every account")
    account_commands.add_parser(
        "demo", help="seed the local demo account (only with LAWC_ENV=local set)"
    )
    prune_ = account_commands.add_parser(
        "prune", help="delete old sign-in attempts and dead sessions"
    )
    prune_.add_argument(
        "--batch",
        type=int,
        default=PRUNE_BATCH,
        help=f"rows deleted per transaction (default {PRUNE_BATCH})",
    )

    openapi = commands.add_parser("openapi", help="write the API's OpenAPI description")
    openapi.add_argument("--output", type=Path, help="write to this file (default: stdout)")
    return parser


# --- commands ---------------------------------------------------------------------- #


def _print_json(value: object) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def _error(message: str) -> None:
    print(f"lawc: {message}", file=sys.stderr)


def _backfill_mistake(args: argparse.Namespace) -> str | None:
    """What is wrong with how a backfill says what to collect: a window or named works."""
    if args.works is None:
        if args.start is None or args.end is None:
            return "a backfill needs --from and --to, or --works with the ids of the works"
        return None
    if args.start is not None or args.end is not None:
        return "--works goes in place of --from and --to: give one or the other"
    if args.route is None or args.defer or args.reuse_run is not None:
        return "--works needs --route, and cannot be used with --defer or --reuse-run"
    return None


async def _run_or_backfill(args: argparse.Namespace, settings: Settings) -> int:
    registry = load_registry()
    try:
        source = registry.get(args.source)
    except UnknownSourceError as error:
        _error(str(error.args[0]))
        return EXIT_USAGE
    backfill = args.command == "backfill"
    kind = RunKind.BACKFILL if backfill else RunKind.MANUAL
    works: list[str] | None = args.works if backfill else None
    if backfill and (mistake := _backfill_mistake(args)):
        _error(mistake)
        return EXIT_USAGE
    window = (args.start, args.end) if backfill and works is None else None
    since = None if backfill else args.since

    if source.config.collect_only and backfill:
        _error(no_backfill(source.key))
        return EXIT_USAGE
    if not backfill and args.reuse_run is not None:
        if args.defer:
            _error("--reuse-run runs in this process, and cannot be queued with --defer")
            return EXIT_USAGE
        if not source.config.collect_only:
            _error(
                f"`lawc run --reuse-run` is only for a source that only keeps copies, and "
                f"{source.key} publishes what it collects: leave --reuse-run out"
            )
            return EXIT_USAGE

    if backfill and args.reuse_run is not None:
        if args.defer or args.route is None:
            _error("--reuse-run needs --route, and cannot be queued with --defer")
            return EXIT_USAGE
        return await _reusing_backfill(args, settings, source)

    if args.defer:
        try:  # what the worker's run would refuse, refused before anything is queued
            check_arguments(source, kind, since, window, args.route)
        except ValueError as error:
            _error(str(error))
            return EXIT_USAGE
        app = create_app(
            conninfo=conninfo_from_url(settings.database_url), registry=registry, environment=None
        )
        try:
            async with app.open_async():
                job_id = await defer_run(
                    app, source.key, kind=kind, route=args.route, since=since, window=window
                )
        except AlreadyEnqueued:
            _error(f"a run of {source.key} is already waiting in the queue")
            return EXIT_BUSY
        print(f"queued {kind.value} run of {source.key} as job {job_id}")
        return EXIT_OK

    if source.config.collect_only:
        return await _keep_copies(args, settings, source)

    environment = open_environment(settings)
    try:
        outcome = await run_pipeline(
            environment,
            source,
            kind=kind,
            since=since,
            window=window,
            route=args.route,
            works=works,
        )
    except SourceBusyError as error:
        _error(str(error))
        return EXIT_BUSY
    except RunCancelledError as error:
        _error(str(error))
        return EXIT_FAILED
    except ValueError as error:
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    return _judged(source.key, outcome.summary(), outcome.run, outcome.publish)


async def _keep_copies(
    args: argparse.Namespace, settings: Settings, source: RegisteredSource
) -> int:
    """`lawc run` of a source that only keeps daily copies (`lawc.runs.collect_only`)."""
    environment = open_environment(settings)
    try:
        outcome = await collect(
            environment, source, since=args.since, route=args.route, reuse_run=args.reuse_run
        )
    except SourceBusyError as error:
        _error(str(error))
        return EXIT_BUSY
    except RunCancelledError as error:
        _error(str(error))
        return EXIT_FAILED
    except ValueError as error:  # CollectOnlyError, or the run's own argument check
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    _print_json(outcome.summary())
    if outcome.complete:
        return EXIT_OK
    _error(
        f"the copy of run {outcome.run.run_id} is not complete: "
        f"{one_line('; '.join(outcome.copies['why']))}. What it got is kept. "
        f"`lawc run {source.key}` on the same day asks only for what is missing"
    )
    return EXIT_FAILED


async def _read_copies(args: argparse.Namespace, settings: Settings) -> int:
    """Read one copy of a source and publish it (`lawc.runs.read_copies`)."""
    try:
        source = load_registry().get(args.source)
    except UnknownSourceError as error:
        _error(str(error.args[0]))
        return EXIT_USAGE
    environment = open_environment(settings)
    try:
        read = await read_copy(
            environment, source, day=args.day, skip_earlier=args.skip_earlier, works=args.works
        )
    except SourceBusyError as error:
        _error(str(error))
        return EXIT_BUSY
    except RunCancelledError as error:
        _error(str(error))
        return EXIT_FAILED
    except ValueError as error:  # ReadRefusedError, or the run's own argument check
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    if read.outcome.publish.verdict not in (RunVerdict.PUBLISHABLE, RunVerdict.HELD):
        _error(
            f"the copy of {read.copy.day} is not published. `lawc read-copies {source.key}` reads "
            f"it again, and `lawc runs close {read.outcome.run.run_id} --reason TEXT` leaves it out"
            if read.works is None
            else f"those documents of the copy of {read.copy.day} are not published. Give the same "
            "command again when what was wrong is mended"
        )
    elif (
        read.works is None
        and _is_first_batch(read.outcome.publish)
        and not read.outcome.publish.changes.published_works
    ):
        _error(
            f"`lawc read-copies {source.key} --works ID ...` publishes some documents of this same "
            "copy as the first batch. Do not close this run: it is released after the batch"
        )
    return _judged(source.key, read.summary(), read.outcome.run, read.outcome.publish)


async def _reusing_backfill(
    args: argparse.Namespace, settings: Settings, source: RegisteredSource
) -> int:
    """A backfill that takes a dead run's stored files (`lawc.runs.reuse`)."""
    environment = open_environment(settings)
    try:
        outcome, reuse = await rerun_reusing(
            environment,
            source,
            args.reuse_run,
            window=(args.start, args.end),
            route=args.route,
        )
    except SourceBusyError as error:
        _error(str(error))
        return EXIT_BUSY
    except RunCancelledError as error:
        _error(str(error))
        return EXIT_FAILED
    except ValueError as error:  # ReuseRefusedError, or the run's own argument check
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    summary = {**outcome.summary(), "reuse": reuse}
    return _judged(source.key, summary, outcome.run, outcome.publish)


def _is_first_batch(publish: PublishOutcome) -> bool:
    """Whether the run is held because a new source's first batch has no room for it."""
    found = cause(publish.verdict, one_line(publish.reason), corrects=False)
    return publish.verdict is RunVerdict.HELD and found == Check.FIRST_BATCH


def _judged(key: str, summary: dict[str, Any], run: RunOutcome, publish: PublishOutcome) -> int:
    """Print a pipeline run's summary and why it is not published; its exit code. The reason
    comes last, on one line."""
    _print_json(summary)
    verdict, reason = publish.verdict, one_line(publish.reason)
    if _is_first_batch(publish):
        _error(f"run {run.run_id} of {key} is held. {reason}")
        return EXIT_OK
    if verdict is RunVerdict.HELD:
        _error(
            f"run {run.run_id} of {key} is held for review. Nothing is published until you run "
            f"`lawc release {run.run_id}`. The reason: {reason}"
        )
        return EXIT_OK
    if verdict is not RunVerdict.PUBLISHABLE:
        _error(f"run {run.run_id} of {key} is {verdict.value}: {reason}")
        return EXIT_FAILED
    return EXIT_OK if run.status == "succeeded" else EXIT_FAILED


def _read_lines(name: str) -> list[str]:
    """The lines of a file, or of standard input for `-`, without the empty ones."""
    text = sys.stdin.read() if name == "-" else Path(name).read_text(encoding="utf-8")
    lines = text.removeprefix("\ufeff").splitlines()  # some editors start a file with a mark
    return [line.strip() for line in lines if line.strip()]


async def _reparse(args: argparse.Namespace, settings: Settings) -> int:
    """Re-parse run N's parse failures (with --all, every document), or read published
    documents again (--expressions), from storage as a new run (`lawc.runs.reparse`,
    `lawc.runs.correct`)."""
    try:
        source = load_registry().get(args.source)
    except UnknownSourceError as error:
        _error(str(error.args[0]))
        return EXIT_USAGE
    names: list[str] = []
    if args.expressions is not None:
        if args.all_documents:
            _error("--all goes with --run; --expressions reads every document it names")
            return EXIT_USAGE
        try:
            names = _read_lines(args.expressions)
        except (OSError, UnicodeDecodeError) as error:
            _error(f"cannot read the list {args.expressions}: {error}")
            return EXIT_USAGE
    environment = open_environment(settings)
    try:
        if args.expressions is not None:
            outcome = await correct_expressions(environment, source, names)
        else:
            outcome = await reparse_run(
                environment, source, args.run_id, all_documents=args.all_documents
            )
    except SourceBusyError as error:
        _error(str(error))
        return EXIT_BUSY
    except RunCancelledError as error:
        _error(str(error))
        return EXIT_FAILED
    except ValueError as error:  # ReparseRefusedError, or the run's own argument check
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    return _judged(source.key, outcome.summary(), outcome.run, outcome.publish)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def _no_key(source: RegisteredSource, settings: Settings, task: str) -> bool:
    """Whether a portal of the source asks for a key that is missing or no key, said on stderr."""
    try:
        portal_keys(source.config.host_policies(), settings)
    except PortalKeyError as error:
        _error(f"can't {task} {source.key}: {error}")
        return True
    return False


async def _discover(args: argparse.Namespace, settings: Settings) -> int:
    """Run one source's discovery through the real fetch layer and print what it finds.

    No blob store, and the database only for the portal's shared pace: fetch state is not
    remembered (every request is unconditional) and fetched bytes stay in memory. Discovery
    reads only what the collector's `discover` reads (feeds, indexes, manifests); no
    document is downloaded.
    """
    registry = load_registry()
    try:
        source = registry.get(args.source)
    except UnknownSourceError:
        known = ", ".join(registry.keys()) or "none"
        _error(
            f"can't discover {args.source}: no source has that key (registered: {known}). "
            f"Run `lawc sources` to list them, or `lawc new-source {args.source}` to start one"
        )
        return EXIT_USAGE
    try:
        route = source.create().route(args.route).name
    except UnknownRouteError as error:
        _error(
            f"can't discover {source.key} through route {args.route!r}: {error}. "
            "Give one of those to --route, or leave --route out for the primary route"
        )
        return EXIT_USAGE
    since = datetime.combine(args.day, time(), tzinfo=UTC)
    try:  # the run's own check: a backfill-only route cannot discover
        check_arguments(source, RunKind.MANUAL, since, None, route)
    except ValueError as error:
        _error(str(error))
        return EXIT_USAGE
    if _no_key(source, settings, "discover"):
        return EXIT_USAGE

    blobstore = InMemoryBlobStore()
    found = 0
    kinds: dict[DocRefKind, int] = dict.fromkeys(DocRefKind, 0)
    works: set[str] = set()
    clock = discovery_clock()
    async with (
        command_pace(f"lawc discover {source.key}", clock) as pace,
        Fetcher(
            source.config.host_policies(),
            blobstore,
            transport=discovery_transport(),
            clock=clock,
            pace=pace,
            settings=settings,
        ) as fetcher,
    ):
        http = SourceHttp(fetcher, blobstore)
        collector = source.create(http)
        try:
            async for ref in collector.discover(since, route=route):
                found += 1
                kinds[ref.kind] += 1
                works.add(ref.native_id)
                print(f"{ref.kind.value:9} {ref.native_id} {ref.expression_native_id or '-'}")
        except (CollectorError, FetchError) as error:
            _error(
                f"discovery of {source.key} broke off after {_plural(found, 'reference')} "
                f"(route {route}): {error}. Retry later, or try another route "
                "(`lawc sources` lists them)"
            )
            return EXIT_FAILED
    documents = _plural(kinds[DocRefKind.DOCUMENT], "document")
    withdrawals = _plural(kinds[DocRefKind.WITHDRAWN], "withdrawal")
    print(
        f"{_plural(found, 'reference')} ({documents}, {withdrawals}) for "
        f"{_plural(len(works), 'work')}: {source.key}, route {route}, "
        f"since {since.isoformat()}"
    )
    outcomes = ", ".join(f"{name} {count}" for name, count in sorted(http.outcomes.items()))
    print(f"requests: {outcomes or 'none'}")
    return EXIT_OK


async def _count(args: argparse.Namespace, settings: Settings) -> int:
    """Count, read-only, the works some routes of a source would read in a backfill.

    One COUNT a route and, for more than one, one of their union: the sum less the
    union is the overlap, works two routes' parts share (a run reads them twice; staging
    keeps one). Documents and days are estimates from the collector's own averages.
    """
    registry = load_registry()
    try:
        source = registry.get(args.source)
    except UnknownSourceError:
        known = ", ".join(registry.keys()) or "none"
        _error(f"can't count {args.source}: no source has that key (registered: {known})")
        return EXIT_USAGE
    offline = source.create()
    if not isinstance(offline, CountsWorks):
        _error(f"{source.key} cannot count its works; only a source with scoped routes can")
        return EXIT_USAGE
    countable = list(offline.countable_routes())
    routes = list(dict.fromkeys(args.routes or countable))
    if refused := [route for route in routes if route not in countable]:
        _error(
            f"route {refused[0]} of {source.key} cannot count; these can: {', '.join(countable)}"
        )
        return EXIT_USAGE
    if args.start > args.end:
        _error(f"the window start {args.start} is after its end {args.end}")
        return EXIT_USAGE
    if _no_key(source, settings, "count"):
        return EXIT_USAGE

    blobstore = InMemoryBlobStore()
    clock = discovery_clock()
    async with (
        command_pace(f"lawc count {source.key}", clock) as pace,
        Fetcher(
            source.config.host_policies(),
            blobstore,
            transport=discovery_transport(),
            clock=clock,
            pace=pace,
            settings=settings,
        ) as fetcher,
    ):
        # The same class as `offline`, which is a CountsWorks.
        collector = cast(CountsWorks, source.create(SourceHttp(fetcher, blobstore)))
        try:
            works = {
                route: await collector.count_works([route], args.start, args.end)
                for route in routes
            }
            distinct = (
                await collector.count_works(routes, args.start, args.end)
                if len(routes) > 1
                else None
            )
        except (CollectorError, FetchError) as error:
            _error(f"the count of {source.key} broke off: {error}. Retry later")
            return EXIT_FAILED

    per_work, per_document = offline.documents_per_work, offline.seconds_per_document

    def line(label: str, count: int) -> str:
        documents = round(count * per_work)
        days = documents * per_document / 86_400
        return f"{label:30} {count:>8,} {documents:>10,} {days:>6.1f}"

    print(f"{source.key}, window {args.start} to {args.end}")
    print(f"{'route':30} {'works':>8} {'documents':>10} {'days':>6}")
    for route, count in works.items():
        print(line(route, count))
    if distinct is not None:
        total = sum(works.values())
        print(line("sum", total))
        print(line("overlap", total - distinct))
        print(line("distinct", distinct))
    print(f"estimates: {per_work} documents a work, {per_document} s a document")
    return EXIT_OK


async def _compare(args: argparse.Namespace, settings: Settings) -> int:
    """Compare a route's list with the published documents (`lawc.runs.compare`)."""
    if (args.dry_run or args.remove_dropped) and not args.record:
        option = "--dry-run" if args.dry_run else "--remove-dropped"
        _error(f"{option} goes with --record; without it, compare writes nothing")
        return EXIT_USAGE
    recording = Recording.NONE
    if args.record:
        recording = Recording.DRY_RUN if args.dry_run else Recording.WRITE
    registry = load_registry()
    try:
        source = registry.get(args.source)
    except UnknownSourceError:
        known = ", ".join(registry.keys()) or "none"
        _error(f"can't compare {args.source}: no source has that key (registered: {known})")
        return EXIT_USAGE
    offline = source.create()
    if not isinstance(offline, ComparesWorks):
        _error(f"{source.key} cannot be compared: none of its routes lists all it holds now")
        return EXIT_USAGE
    if args.route not in (comparable := offline.comparable_routes()):
        _error(
            f"route {args.route} of {source.key} cannot be compared; "
            f"these can: {', '.join(comparable)}"
        )
        return EXIT_USAGE
    if _no_key(source, settings, "compare"):
        return EXIT_USAGE
    environment = open_environment(settings)
    try:
        result = await compare_route(
            environment, source, args.route, recording, remove=args.remove_dropped
        )
    except NothingCollectedError as error:
        _error(str(error))
        return EXIT_USAGE
    except SourceBusyError as error:
        _error(f"{error}; compare when it has ended, so the source gets no double pace")
        return EXIT_BUSY
    finally:
        await environment.aclose()
    for line in comparison_report(result, (offline.named_works_route, offline.named_works_max)):
        print(line)
    return EXIT_FAILED if result.incomplete() else EXIT_OK


def _incident_tracker(
    settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> IncidentTracker:
    """The incident tracker as the worker's triage builds it (`HealerRuntime.from_settings`)."""
    return IncidentTracker(
        SqlIncidentStore(sessions),
        stale_after=timedelta(seconds=2 * settings.healer_session_timeout_seconds),
    )


async def _heal_after_release(
    settings: Settings, sessions: async_sessionmaker[AsyncSession], run_id: int, source_key: str
) -> dict[str, Any] | None:
    """A released run is a published one: heal the source's active incident, as the
    worker's triage does for a run judged `publishable` (docs/repair-agent.md §9).

    Returns the incident as `lawc release` prints it (key and state), or None without
    one. `on_triage` keeps the worker's rules: an incident a live session is
    investigating is returned as it is, and a stale one goes to `unhealed` before it
    heals. An incident a newer run opened or last joined is left open, with
    `left_open` saying why: releasing an older run says nothing about that failure. So is
    any incident when the released run got too little (`lawc.health.known_again`): what it
    found is published, and that does not show that the fault is solved. The
    heal is here, not in `release_run`, so a new caller of `release_run` must heal too.
    """
    tracker = _incident_tracker(settings, sessions)
    active = await tracker.store.active_for(source_key)
    if active is None:
        return None
    if active.last_run_id > run_id:
        log.info(
            "released run is older than the incident's last run: incident left open",
            extra={
                "source": source_key,
                "incident": active.key,
                "run_id": run_id,
                "newer_run_id": active.last_run_id,
            },
        )
        return {
            "key": active.key,
            "state": active.state.value,
            "left_open": f"newer failing run {active.last_run_id}",
        }
    async with sessions() as session:
        lacks = shortfall((await session.get_one(Run, run_id)).stats)
    if lacks is not None:
        log.info(
            "released run got too little: incident left open",
            extra={"source": source_key, "incident": active.key, "run_id": run_id},
        )
        return {
            "key": active.key,
            "state": active.state.value,
            "left_open": f"the released run got too little: {lacks}",
        }
    decision = TriageDecision(
        run_id=run_id,
        source_key=source_key,
        verdict=RunVerdict.PUBLISHABLE,
        reason=f"run {run_id} released by hand",
        actions=(),
        checks=(),
        route=None,
        transient=False,
    )
    record: IncidentRecord | None = await tracker.on_triage(decision)
    return None if record is None else {"key": record.key, "state": record.state.value}


async def _release(args: argparse.Namespace, settings: Settings) -> int:
    environment = open_environment(settings)
    incident: dict[str, Any] | None = None
    healed = True
    try:
        outcome = await release_run(environment.session_factory, args.run_id, reason=args.reason)
        if outcome.published:
            try:
                incident = await _heal_after_release(
                    settings, environment.session_factory, outcome.run_id, outcome.source_key
                )
            except Exception as error:  # the run is published; the incident needs a person
                healed = False
                _error(
                    f"run {outcome.run_id} is published, but its source's incident could not "
                    f"be healed ({type(error).__name__}: {error}); it stays open until the "
                    "next publishable run of the worker heals it"
                )
    except ReleaseRefusedError as error:
        _error(str(error))
        return EXIT_USAGE
    except PublishFailedError as error:
        _error(str(error))
        return EXIT_FAILED
    finally:
        await environment.aclose()
    _print_json({**outcome.summary(), "incident": incident})
    return EXIT_OK if healed else EXIT_FAILED


async def _batch(args: argparse.Namespace, settings: Settings) -> int:
    """`lawc batch release` and `show`: a new source's first batch (`lawc.runs.batch_release`)."""
    environment = open_environment(settings)
    try:
        source = load_registry().get(args.source)
        if args.batch_command == "show":
            batch = await show_batch(environment.session_factory, source)
            if args.json:
                _print_json(batch.summary())
            else:
                print("\n".join(batch.lines()))
        else:
            released = await release_batch(
                environment.session_factory, source, args.run_id, by=args.by, why=args.why
            )
            _print_json(released.summary())
    except UnknownSourceError as error:
        _error(str(error.args[0]))
        return EXIT_USAGE
    except BatchReleaseRefusedError as error:
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    return EXIT_OK


async def _runs(args: argparse.Namespace, settings: Settings) -> int:
    """`lawc runs cancel` and `close`: the run's lock must be free (docs/operations.md §2)."""
    environment = open_environment(settings)
    work = cancel_run if args.runs_command == "cancel" else close_run
    done = "cancelled" if args.runs_command == "cancel" else "closed"
    ended: Cancelled | Closed
    try:
        ended = await work(
            environment.engine, environment.session_factory, args.run_id, reason=args.reason
        )
    except UnknownRunError as error:
        _error(str(error))
        return EXIT_USAGE
    except (CancelRefusedError, CloseRefusedError) as error:
        _error(str(error))
        return EXIT_USAGE
    except SourceBusyError as error:
        _error(
            f"run {args.run_id} is not {done}: a run or publish of {error.source_key} holds "
            "its lock, so it is still going; "
            + (
                "stop it first (docs/operations.md §2), then cancel it"
                if done == "cancelled"
                else "close it when that has ended"
            )
        )
        return EXIT_FAILED
    except (DBAPIError, OSError) as away:
        name = type(away.orig if isinstance(away, DBAPIError) else away).__name__
        if is_answer(away):
            _error(f"the database refused it ({name}), so run {args.run_id} is not {done}")
            return EXIT_FAILED
        _error(
            f"no answer from the database ({name}); when it is back, run the command again: "
            f"it changes nothing when the run is {done} already"
        )
        return EXIT_FAILED
    finally:
        await environment.aclose()
    _print_json(ended.summary())
    if isinstance(ended, Closed) and ended.judged:
        print(
            "A phone alert about this run goes on until a later run of "
            f"{ended.source_key} is judged.",
            file=sys.stderr,
        )
    return EXIT_OK


async def _publish(args: argparse.Namespace, settings: Settings) -> int:
    """Publish again, by hand, a run whose publish died (no cap on attempts)."""
    registry = load_registry()
    environment = open_environment(settings)
    try:
        async with environment.session_factory() as session:
            found = (
                await session.execute(
                    select(Source.key, Run.stats.has_key(COPIES))
                    .join(Run, Run.source_id == Source.id)
                    .where(Run.id == args.run_id)
                )
            ).one_or_none()
        if found is None:
            _error(f"there is no run with id {args.run_id}; `lawc run` prints it as run_id")
            return EXIT_USAGE
        key, only_copies = found
        if only_copies:
            _error(f"run {args.run_id} cannot be published: {what_to_do(key)}")
            return EXIT_USAGE
        try:
            source = registry.get(key)
        except UnknownSourceError as error:
            _error(str(error.args[0]))
            return EXIT_USAGE
        result = await republish_run(
            environment,
            source,
            args.run_id,
            provider=default_verdict_provider(),
            retention=staging_retention(settings),
            limit=None,
        )
    finally:
        await environment.aclose()
    if result.status == "busy":
        _error(f"a run or publish of {source.key} holds its lock; try again when it ends")
        return EXIT_BUSY
    if result.status == "not_pending":
        _error(
            f"run {args.run_id} is not waiting for a publish: only a succeeded run with no "
            "verdict is (it is judged, still running, failed or cancelled)"
        )
        return EXIT_USAGE
    if result.status == "expired":
        _error(
            f"run {args.run_id} finished more than {settings.worker_staged_item_retention_days} "
            "days ago, past the staging retention: its staged items are being deleted, so it "
            f"is not published; collect again (`lawc run {source.key}`, or for a backfill "
            "`lawc backfill` with the same window or works)"
        )
        return EXIT_USAGE
    _print_json(result.summary())
    return EXIT_OK


def _replay(args: argparse.Namespace) -> int:
    try:
        source = load_registry().get(args.source)
        results = replay_source(
            source, update=args.update, cases=set(args.case) if args.case else None
        )
    except UnknownSourceError as error:
        _error(str(error.args[0]))
        return EXIT_USAGE
    except (FixtureError, RegistryError) as error:
        _error(str(error))
        return EXIT_USAGE
    print(format_report(results))
    return EXIT_OK if all(result.ok for result in results) else EXIT_FAILED


def _new_source(args: argparse.Namespace) -> int:
    try:
        path = scaffold_source(args.name, args.dest)
    except ScaffoldError as error:
        _error(str(error))
        return EXIT_USAGE
    print(f"created {path}")
    print(f"next: work through {ONBOARDING}, then fill in source.toml, the marks and")
    print("the second reading (second_reading.py), the collector and fixtures/; the contract")
    print("suite (tests/collectors) checks it.")
    return EXIT_OK


async def _keys(args: argparse.Namespace, settings: Settings) -> int:
    if args.keys_command == "demo":
        # Refused before any connection: a process that may not hold the demo key does
        # not touch the database for it.
        reason = demo_key_refusal(settings)
        if reason is not None:
            _error(
                f"won't seed the demo API key: {reason}. The demo key is public, so it "
                "exists only on a local stack that says so: set LAWC_ENV=local (the local "
                "stack's .env, copied from .env.example, does) and run it again"
            )
            return EXIT_USAGE
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    try:
        if args.keys_command == "create":
            return await _keys_create(args, settings, sessions)
        if args.keys_command == "revoke":
            return await _keys_revoke(args, sessions)
        if args.keys_command == "demo":
            return await _keys_demo(settings, sessions)
        return await _keys_list(settings, sessions)
    finally:
        await engine.dispose()


async def _keys_demo(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions.begin() as session:
        demo = await ensure_demo_key(session, settings)
    # The key alone on stdout, like `keys create`; everything else on stderr.
    print(DEMO_API_KEY)
    owner = f"{demo.owner} (label {demo.label or '-'})"
    if demo.created:
        said = f"Seeded the local demo key lawc_{DEMO_PREFIX}_... for {owner}."
    else:
        said = f"The local demo key lawc_{DEMO_PREFIX}_... already exists, for {owner}."
    if demo.revoked_at is not None:
        revoked_on = demo.revoked_at.astimezone(UTC).date().isoformat()
        said += (
            f" It was revoked on {revoked_on}, so requests with it get a 401; this command "
            "does not undo that."
        )
    print(
        f"{said}\nIt is public and works only where LAWC_ENV=local is set. Send it as "
        "`Authorization: Bearer <key>`, for example:\n"
        f'  curl -H "Authorization: Bearer {DEMO_API_KEY}" http://localhost:8100/v1/sources',
        file=sys.stderr,
    )
    return EXIT_OK


async def _keys_create(
    args: argparse.Namespace, settings: Settings, sessions: async_sessionmaker[AsyncSession]
) -> int:
    try:
        async with sessions.begin() as session:
            issued = await create_key(
                session, owner=args.owner, label=args.label, daily_quota=args.quota
            )
    except ValueError as error:
        _error(f"can't create the key: {error}")
        return EXIT_USAGE
    quota = (
        f"{_plural(issued.daily_quota, 'request')}"
        if issued.daily_quota
        else f"the default, {_plural(settings.api_default_daily_quota, 'request')}"
    )
    # The key alone on stdout, so it can be piped; everything else on stderr.
    print(issued.key)
    print(
        f"Created key lawc_{issued.prefix}_... for {issued.owner} ({quota} per UTC day).\n"
        "This is the only time the key is shown: law-collector stores only its hash. Give "
        "it to its owner over a private channel; they send it as `Authorization: Bearer "
        f"<key>`. Revoke it with `lawc keys revoke {issued.prefix}`.",
        file=sys.stderr,
    )
    return EXIT_OK


async def _keys_revoke(args: argparse.Namespace, sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions.begin() as session:
        revocation = await revoke_key(session, args.prefix)
    if revocation is None:
        _error(
            f"no API key has the prefix {args.prefix} (the 12 characters after `lawc_`). "
            "`lawc keys list` shows every key's prefix"
        )
        return EXIT_USAGE
    when = revocation.revoked_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    if revocation.already:
        print(f"{revocation.prefix} ({revocation.owner}) was already revoked on {when}")
    else:
        print(
            f"revoked {revocation.prefix} ({revocation.owner}) at {when}; requests with it "
            "now get a 401"
        )
    return EXIT_OK


async def _keys_list(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        keys = await list_keys(session)
    if not keys:
        print("no API keys yet; `lawc keys create --owner <who>` issues one")
        return EXIT_OK
    default = f"{settings.api_default_daily_quota} (default)"
    rows = [["prefix", "owner", "label", "quota", "created", "revoked", "last used"]]
    rows.extend(
        [
            key.prefix,
            key.owner,
            key.label or "-",
            str(key.daily_quota) if key.daily_quota else default,
            key.created_at.astimezone(UTC).date().isoformat(),
            key.revoked_at.astimezone(UTC).date().isoformat() if key.revoked_at else "-",
            key.last_used.isoformat() if key.last_used else "-",
        ]
        for key in keys
    )
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    for row in rows:
        print(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        )
    return EXIT_OK


def _read_password(args: argparse.Namespace) -> str | None:
    """The new password: one line of stdin, or typed twice at a prompt. None (after saying
    why) when the two prompts differ."""
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    first = getpass.getpass("New password: ")
    if getpass.getpass("Type the password again: ") != first:
        _error("the two passwords do not match; nothing was changed")
        return None
    return first


async def _accounts(args: argparse.Namespace, settings: Settings) -> int:
    command = args.accounts_command
    if command == "demo":
        # Refused before any connection, like `keys demo`.
        reason = demo_key_refusal(settings)
        if reason is not None:
            _error(
                f"won't seed the demo account: {reason}. The demo login is public, so it "
                "exists only on a local stack that says so: set LAWC_ENV=local (the local "
                "stack's .env, copied from .env.example, does) and run it again"
            )
            return EXIT_USAGE
    password = None
    if command in {"create", "set-password"}:
        password = _read_password(args)
        if password is None:
            return EXIT_USAGE
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    try:
        if command == "list":
            return await _accounts_list(sessions)
        if command == "demo":
            return await _accounts_demo(settings, sessions)
        if command == "prune":
            return await _accounts_prune(settings, sessions, max(1, args.batch))
        return await _accounts_change(args, password, sessions)
    finally:
        await engine.dispose()


async def _accounts_change(
    args: argparse.Namespace, password: str | None, sessions: async_sessionmaker[AsyncSession]
) -> int:
    now = datetime.now(UTC)
    try:
        async with sessions.begin() as session:
            if args.accounts_command == "create":
                account = await create_account(
                    session,
                    email=args.email,
                    password=password or "",
                    username=args.username,
                    display_name=args.display_name,
                )
                print(
                    f"created the account {account.email}; it signs in to the web app at /app. "
                    "Give its owner the password over a private channel"
                )
                return EXIT_OK
            if args.accounts_command == "set-password":
                account = await set_password(
                    session, email=args.email, password=password or "", now=now
                )
                print(f"set a new password for {account.email}; its sessions have ended")
                return EXIT_OK
            disabled = await disable_account(session, email=args.email, now=now)
    except (AccountExistsError, UnknownAccountError, ValueError) as error:
        message = str(error.args[0]) if error.args else str(error)
        _error(f"can't {args.accounts_command} the account: {message}")
        return EXIT_USAGE
    when = disabled.disabled_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")
    if disabled.already:
        print(f"{disabled.email} was already disabled on {when}")
    else:
        print(f"disabled {disabled.email} at {when}; it can't sign in, and its sessions ended")
    if disabled.active_keys:
        prefixes = ", ".join(disabled.active_keys)
        print(
            f"its API keys still work on /v1 until revoked: {prefixes} "
            "(`lawc keys revoke <prefix>`)"
        )
    return EXIT_OK


async def _accounts_list(sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions() as session:
        accounts = await list_accounts(session)
    if not accounts:
        print("no accounts yet; `lawc accounts create --email <email>` creates one")
        return EXIT_OK
    rows = [["email", "username", "name", "created", "disabled", "active keys"]]
    rows.extend(
        [
            account.email,
            account.username or "-",
            account.display_name or "-",
            account.created_at.astimezone(UTC).date().isoformat(),
            account.disabled_at.astimezone(UTC).date().isoformat() if account.disabled_at else "-",
            str(account.active_keys),
        ]
        for account in accounts
    )
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]))]
    for row in rows:
        print(
            "  ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)).rstrip()
        )
    return EXIT_OK


async def _accounts_prune(
    settings: Settings, sessions: async_sessionmaker[AsyncSession], batch: int
) -> int:
    attempts = dead = 0
    while True:
        # Short transactions, so a large backlog never holds locks for long.
        async with sessions.begin() as session:
            pruned = await prune(session, now=datetime.now(UTC), settings=settings, limit=batch)
        attempts += pruned.attempts
        dead += pruned.sessions
        if pruned.attempts < batch and pruned.sessions < batch:
            break
    if attempts == dead == 0:
        print("nothing to prune: no sign-in attempt is past the window and no session is dead")
    else:
        print(
            f"deleted {_plural(attempts, 'sign-in attempt')} past the throttling window and "
            f"{_plural(dead, 'session')} that had ended, expired or gone idle"
        )
    return EXIT_OK


async def _accounts_demo(settings: Settings, sessions: async_sessionmaker[AsyncSession]) -> int:
    async with sessions.begin() as session:
        demo = await ensure_demo_account(session, settings)
    # The login on stdout; everything else on stderr.
    print(f"email: {demo.email}\npassword: {settings.demo_password.get_secret_value()}")
    if demo.created:
        said = f"Seeded the local demo account {demo.email}, owner of the demo API key."
    else:
        said = f"The local demo account {demo.email} already exists."
        if demo.password_reset:
            said += " Its password was set back to the demo password."
    if demo.disabled_at is not None:
        said += " It is disabled, so it can't sign in; this command does not undo that."
    print(
        f"{said}\nIt is public and signs in only where LAWC_ENV=local is set, at "
        "http://localhost:8100/app/.",
        file=sys.stderr,
    )
    return EXIT_OK


def _openapi(args: argparse.Namespace) -> int:
    try:
        description = export_openapi()
    except Exception as error:
        _error(f"could not build the OpenAPI description: {type(error).__name__}: {error}")
        return EXIT_FAILED
    if args.output is None:
        sys.stdout.write(description)
        return EXIT_OK
    args.output.write_text(description, encoding="utf-8")
    print(f"wrote {args.output}", file=sys.stderr)
    return EXIT_OK


def _sources() -> int:
    registry = load_registry()
    if not len(registry):
        print(f"no sources registered yet; `lawc new-source <name>` starts one ({ONBOARDING})")
        return EXIT_OK
    for source in registry:
        schedule = source.config.schedule
        state = "enabled" if source.config.enabled else "disabled"
        routes = ", ".join(route.name for route in source.create().routes())
        line = f"{source.key:20} {state:9} {schedule.cron!r} {schedule.timezone:18} {routes}"
        print(f"{line}  (only keeps copies)" if source.config.collect_only else line)
    return EXIT_OK


async def main_async(argv: Sequence[str] | None = None) -> int:
    """Every command except `api`, inside a running event loop."""
    args = _parser().parse_args(argv)
    return await _dispatch(args)


LOGGED_ONE_OFFS = frozenset(
    {
        "run",
        "backfill",
        "read-copies",
        "release",
        "batch",
        "reparse",
        "publish",
        "compare",
        "check-texts",
    }
)
"""The commands that work long in their own process, as a one-off container does, and `batch`:
who released a first batch, and why, goes into the log."""


def _log_to_stderr(settings: Settings) -> None:
    """Log a one-off's work as JSON lines on stderr: stdout is its outcome alone. The HTTP
    client's line a request is left out, or a backfill of 100,000 documents would push
    everything else out of the container's rotated log."""
    configure_logging(settings.log_level, sys.stderr)
    logging.getLogger("httpx2").setLevel(logging.WARNING)


async def _until_stopped(work: Coroutine[Any, Any, int]) -> int:
    """`work`, for a command that asks a portal: SIGTERM (`docker stop`) cancels it. Its run
    is then closed as `cancelled`, and a refusal it just met still gets into the record. A
    second signal gets the default action."""
    log = logging.getLogger("lawc.runs")
    loop, task, stopping = asyncio.get_running_loop(), asyncio.ensure_future(work), False

    def stop() -> None:
        nonlocal stopping
        stopping = True
        loop.remove_signal_handler(signal.SIGTERM)
        log.warning("stopping, as SIGTERM asks: no new request goes out")
        task.cancel()

    loop.add_signal_handler(signal.SIGTERM, stop)
    try:
        return await task
    except asyncio.CancelledError:
        if not stopping:
            raise
    except Exception as error:
        if not stopping:
            raise
        log.error("stopped, and it ended with an error (%s)", type(error).__name__)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)
    return EXIT_STOPPED


async def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "replay":
        return _replay(args)
    if args.command == "new-source":
        return _new_source(args)
    if args.command == "sources":
        return _sources()
    if args.command == "openapi":
        return _openapi(args)
    settings = get_settings()
    if args.command == "discover":
        return await _discover(args, settings)
    if args.command == "count":
        return await _count(args, settings)
    if args.command == "worker":
        configure_logging(settings.log_level)
        await run_worker(settings)
        return EXIT_OK
    if args.command in LOGGED_ONE_OFFS:
        _log_to_stderr(settings)
    if args.command in {"run", "backfill"}:
        return await _until_stopped(_run_or_backfill(args, settings))
    if args.command == "compare":
        return await _until_stopped(_compare(args, settings))
    if args.command == "release":
        return await _release(args, settings)
    if args.command == "read-copies":
        return await _read_copies(args, settings)
    if args.command == "reparse":
        return await _reparse(args, settings)
    if args.command == "check-texts":
        return await run_check_texts(args, settings, load_registry(), open_environment, _error)
    if args.command == "publish":
        return await _publish(args, settings)
    if args.command == "batch":
        return await _batch(args, settings)
    if args.command == "runs":
        return await _runs(args, settings)
    if args.command == "agent":
        return await run_agent(args, settings, _error)
    if args.command == "digest":
        return await run_digest(args, settings, load_registry(), _error)
    if args.command == "notes":
        return await run_notes(args, settings, load_registry(), _error)
    if args.command == "rates":
        return await run_rates(args, settings, load_registry(), _error)
    if args.command == "keys":
        return await _keys(args, settings)
    if args.command == "accounts":
        return await _accounts(args, settings)
    msg = f"{args.command} cannot run inside an event loop; use `lawc {args.command}`"
    raise RuntimeError(msg)


def main(argv: Sequence[str] | None = None) -> int:
    """The `lawc` entry point."""
    args = _parser().parse_args(argv)
    # Postgres shows it as the name of every connection of this process, whoever opens it
    # (`lawc.runs.machine_metrics` counts them by program). A name in the URL wins.
    os.environ.setdefault("PGAPPNAME", f"lawc {args.command}")
    if args.command == "api":
        settings = get_settings()
        configure_logging(settings.log_level)
        run_api(settings)
        return EXIT_OK
    return asyncio.run(_dispatch(args))

"""The `lawc` command line, also the image's entry point (`python -m lawc <command>`).

Processes:
    lawc api                     the HTTP API (placeholder until W13)
    lawc worker                  the procrastinate worker: scheduled and queued runs

Sources:
    lawc sources                 list the registered sources and their schedules
    lawc run <source>            run a source now, in this process (or --defer to queue it)
    lawc backfill <source> --from DATE --to DATE
    lawc release <run_id>        publish a run the pipeline held for review
    lawc replay <source>         re-parse the golden fixtures and compare every field
    lawc new-source <name>       scaffold a source package from the template

`run` and `backfill` go through the pipeline: the run is staged, judged and published
only if publishable (docs/pipeline.md).

Exit codes: 0 success (for a run: published, or held for review); 1 a failed or
quarantined run, a replay mismatch, or a release that could not publish; 2 a usage error
(an unknown source, a bad argument, a run that is not held); 3 the source is busy (a run
is in progress or already queued).
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from pathlib import Path

from procrastinate.exceptions import AlreadyEnqueued

from lawc import __version__
from lawc.collectors.registry import Registry, RegistryError, UnknownSourceError
from lawc.collectors.scaffold import ScaffoldError, scaffold_source
from lawc.config import Settings, get_settings
from lawc.db.models import RunKind, RunVerdict
from lawc.logging import configure_logging
from lawc.pipeline import PublishFailedError, ReleaseRefusedError, release_run, run_pipeline
from lawc.roles import run_api
from lawc.runs.jobs import conninfo_from_url, create_app, defer_run
from lawc.runs.locking import SourceBusyError
from lawc.runs.replay import FixtureError, format_report, replay_source
from lawc.runs.service import RunEnvironment
from lawc.runs.worker import run_worker

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_BUSY = 0, 1, 2, 3
ONBOARDING = "docs/sources/README.md"


def load_registry() -> Registry:
    """Every source package under lawc.collectors (tests replace this)."""
    return Registry.discover()


def open_environment(settings: Settings) -> RunEnvironment:
    """Postgres and Garage from the settings (tests replace this)."""
    return RunEnvironment.from_settings(settings)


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


def _date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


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

    backfill = commands.add_parser("backfill", help="collect a source's history for a window")
    backfill.add_argument("source")
    backfill.add_argument("--from", dest="start", type=_date, required=True, metavar="DATE")
    backfill.add_argument("--to", dest="end", type=_date, required=True, metavar="DATE")
    backfill.add_argument("--route", help="a backfill route (default: the primary route)")
    backfill.add_argument("--defer", action="store_true", help="queue it for the worker instead")

    release = commands.add_parser("release", help="publish a run held for review")
    release.add_argument("run_id", type=int, help="the held run's id (`lawc run` prints it)")
    release.add_argument("--reason", help="why it is released, kept in the run's verdict_reason")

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
    return parser


# --- commands ---------------------------------------------------------------------- #


def _print_json(value: object) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def _error(message: str) -> None:
    print(f"lawc: {message}", file=sys.stderr)


async def _run_or_backfill(args: argparse.Namespace, settings: Settings) -> int:
    registry = load_registry()
    try:
        source = registry.get(args.source)
    except UnknownSourceError as error:
        _error(str(error.args[0]))
        return EXIT_USAGE
    backfill = args.command == "backfill"
    kind = RunKind.BACKFILL if backfill else RunKind.MANUAL
    window = (args.start, args.end) if backfill else None
    since = None if backfill else args.since

    if args.defer:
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

    environment = open_environment(settings)
    try:
        outcome = await run_pipeline(
            environment, source, kind=kind, since=since, window=window, route=args.route
        )
    except SourceBusyError as error:
        _error(str(error))
        return EXIT_BUSY
    except ValueError as error:
        _error(str(error))
        return EXIT_USAGE
    finally:
        await environment.aclose()
    _print_json(outcome.summary())
    verdict = outcome.publish.verdict
    if verdict is RunVerdict.HELD:
        run_id = outcome.run.run_id
        _error(
            f"run {run_id} of {source.key} is held for review: {outcome.publish.reason}. "
            f"Nothing is published until you run `lawc release {run_id}`"
        )
        return EXIT_OK
    if verdict is not RunVerdict.PUBLISHABLE:
        _error(
            f"run {outcome.run.run_id} of {source.key} is {verdict.value}: {outcome.publish.reason}"
        )
        return EXIT_FAILED
    return EXIT_OK if outcome.run.status == "succeeded" else EXIT_FAILED


async def _release(args: argparse.Namespace, settings: Settings) -> int:
    environment = open_environment(settings)
    try:
        outcome = await release_run(environment.session_factory, args.run_id, reason=args.reason)
    except ReleaseRefusedError as error:
        _error(str(error))
        return EXIT_USAGE
    except PublishFailedError as error:
        _error(str(error))
        return EXIT_FAILED
    finally:
        await environment.aclose()
    _print_json(outcome.summary())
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
    print(f"next: work through {ONBOARDING}, then fill in source.toml, the collector")
    print("and fixtures/; the contract suite (tests/collectors) checks it.")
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
        print(line)
    return EXIT_OK


async def main_async(argv: Sequence[str] | None = None) -> int:
    """Every command except `api`, inside a running event loop."""
    args = _parser().parse_args(argv)
    return await _dispatch(args)


async def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "replay":
        return _replay(args)
    if args.command == "new-source":
        return _new_source(args)
    if args.command == "sources":
        return _sources()
    settings = get_settings()
    if args.command == "worker":
        configure_logging(settings.log_level)
        await run_worker(settings)
        return EXIT_OK
    if args.command in {"run", "backfill"}:
        return await _run_or_backfill(args, settings)
    if args.command == "release":
        return await _release(args, settings)
    msg = f"{args.command} cannot run inside an event loop; use `lawc {args.command}`"
    raise RuntimeError(msg)


def main(argv: Sequence[str] | None = None) -> int:
    """The `lawc` entry point."""
    args = _parser().parse_args(argv)
    if args.command == "api":
        settings = get_settings()
        configure_logging(settings.log_level)
        run_api(settings)
        return EXIT_OK
    return asyncio.run(_dispatch(args))

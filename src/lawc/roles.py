"""The processes the one image runs, chosen by command: `python -m lawc api|worker`.

Both are placeholders that give the local stack and Compose healthchecks something real to
run. W13 replaces the API app (`lawc.api`), and W5 replaces the worker loop with the
procrastinate worker and the `lawc` CLI.
"""

import argparse
import logging
import signal
import threading
from collections.abc import Callable, Sequence
from types import FrameType

import uvicorn
from fastapi import FastAPI, Response
from prometheus_client import Counter

from lawc import __version__
from lawc.config import Settings, get_settings
from lawc.logging import configure_logging
from lawc.metrics import render_metrics, start_metrics_server

log = logging.getLogger(__name__)

WORKER_HEARTBEATS = Counter("lawc_worker_heartbeats", "Iterations of the placeholder worker loop.")


def create_app() -> FastAPI:
    """The placeholder API: a health check and metrics, and no docs pages yet."""
    app = FastAPI(
        title="law-collector",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/metrics")
    def metrics() -> Response:
        body, content_type = render_metrics()
        return Response(content=body, media_type=content_type)

    return app


def run_api(settings: Settings) -> None:
    """Serve the API with uvicorn; its logs go through the JSON root logger."""
    uvicorn.run(create_app(), host=settings.api_host, port=settings.api_port, log_config=None)


def run_worker(
    settings: Settings,
    stop: threading.Event | None = None,
    on_started: Callable[[int], None] | None = None,
) -> None:
    """Beat every `worker_interval_seconds` until `stop` is set, serving metrics meanwhile."""
    stop = stop if stop is not None else threading.Event()
    server = start_metrics_server(settings.metrics_port)
    try:
        log.info("worker started", extra={"metrics_port": server.port})
        if on_started is not None:
            on_started(server.port)
        while not stop.is_set():
            WORKER_HEARTBEATS.inc()
            log.debug("worker heartbeat")
            stop.wait(settings.worker_interval_seconds)
        log.info("worker stopped")
    finally:
        server.stop()


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m lawc",
        description="Run one law-collector process.",
    )
    parser.add_argument(
        "role",
        choices=["api", "worker"],
        help="api: the HTTP API; worker: the background worker",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the container: configure logging, then run the chosen role."""
    args = _parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    log.info("starting", extra={"role": args.role, "version": __version__, "env": settings.env})

    if args.role == "api":
        run_api(settings)
        return 0

    stop = threading.Event()

    def _request_stop(signum: int, _frame: FrameType | None) -> None:
        log.info("stop requested", extra={"signal": signal.Signals(signum).name})
        stop.set()

    previous = {sig: signal.signal(sig, _request_stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        run_worker(settings, stop=stop)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
    return 0

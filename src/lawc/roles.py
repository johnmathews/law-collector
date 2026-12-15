"""The API process, run by `lawc api` (`python -m lawc api` in the image).

The app is `lawc.api.app.create_app` (docs/api.md); this module serves it with uvicorn.
The worker is `lawc.runs.worker`.

The app port is the public one: in production it is Traefik's upstream behind the
Cloudflare tunnel. So the served app answers /metrics, and every path under it, with the
API's own 404 (`WithoutMetrics`), and the process serves its metrics on a port of their
own, `api_metrics_port`, which Compose publishes on the LAN address only, as the worker's
(docs/operations.md §1). The one exception is the local stack (`LAWC_ENV=local`, which can
only be set explicitly): it publishes the API on 127.0.0.1 alone, and its quick check
reads /metrics there. Production, the tests and a deployment that forgets `LAWC_ENV` all
get the 404.
"""

import inspect
import logging

import uvicorn
from fastapi import FastAPI
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from lawc.api.app import create_app
from lawc.config import Settings
from lawc.metrics import start_metrics_server

log = logging.getLogger(__name__)

METRICS_PATH = "/metrics"


def _is_metrics_path(path: str) -> bool:
    return path == METRICS_PATH or path.startswith(f"{METRICS_PATH}/")


class WithoutMetrics:
    """The API with /metrics, and every path under it, answered by the API's own 404."""

    def __init__(self, app: FastAPI) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _is_metrics_path(scope["path"]):
            await self.app(scope, receive, send)
            return
        # The handler the API gives any unknown path, so the reply says nothing more.
        handler = self.app.exception_handlers[HTTPException]
        response = handler(Request(scope, receive), HTTPException(status_code=404))
        if inspect.isawaitable(response):
            response = await response
        await response(scope, receive, send)


def serve_app(settings: Settings) -> ASGIApp:
    """The app the API port serves: without /metrics, except in the local stack."""
    app = create_app(settings)
    return app if settings.env == "local" else WithoutMetrics(app)


def run_api(settings: Settings) -> None:
    """Serve the API with uvicorn, and its metrics on `api_metrics_port`.

    Logs go through the JSON root logger.
    """
    metrics = start_metrics_server(settings.api_metrics_port)
    log.info("API metrics served", extra={"metrics_port": metrics.port})
    try:
        uvicorn.run(
            serve_app(settings), host=settings.api_host, port=settings.api_port, log_config=None
        )
    finally:
        metrics.stop()


__all__ = ["METRICS_PATH", "WithoutMetrics", "create_app", "run_api", "serve_app"]

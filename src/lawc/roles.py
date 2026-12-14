"""The placeholder API process, run by `lawc api` (`python -m lawc api` in the image).

It gives the local stack and the Compose healthcheck something real to serve until W13
replaces it with the API in `lawc.api`. The worker is real now: `lawc.runs.worker`.
"""

import uvicorn
from fastapi import FastAPI, Response

from lawc import __version__
from lawc.config import Settings
from lawc.metrics import render_metrics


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

"""The API process, run by `lawc api` (`python -m lawc api` in the image).

The app is `lawc.api.app.create_app` (docs/api.md); this module serves it with uvicorn.
The worker is `lawc.runs.worker`.
"""

import uvicorn

from lawc.api.app import create_app
from lawc.config import Settings


def run_api(settings: Settings) -> None:
    """Serve the API with uvicorn; its logs go through the JSON root logger."""
    uvicorn.run(
        create_app(settings), host=settings.api_host, port=settings.api_port, log_config=None
    )


__all__ = ["create_app", "run_api"]

"""The API's endpoints, one module per area.

`lawc.api.app.create_app` includes the `router` (or `routers`) of every module here, in
module-name order: the `/v1` endpoints. Build each with `lawc.api.metering.metered_router()`.

`account` is the exception: it defines no `router`. Its `web_router` is the web app's own
API, which `create_app` mounts at `/app/api` as an app of its own (`create_web_api`),
outside `/v1` and its OpenAPI description (docs/web-app.md).
"""

# syntax=docker/dockerfile:1
# One image for every law-collector process; the command picks the role:
#   docker run IMAGE api      (the HTTP API, the default)
#   docker run IMAGE worker   (the background worker)

ARG PYTHON_IMAGE=python:3.13-slim-trixie
# The web app's build: the same Node release as web/.nvmrc and package.json "engines".
ARG NODE_IMAGE=node:22.24.0-trixie-slim

# --- web: build the subscriber web app (web/, docs/web-app.md §10) into webapp/ ---
# Static files again, so this stage also runs on the build machine's own platform.
FROM --platform=$BUILDPLATFORM ${NODE_IMAGE} AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm \
    npm ci --no-audit --no-fund
COPY web ./
# Vite writes to ../src/lawc/api/webapp, so the output lands in /src/src/lawc/api/webapp.
RUN npm run build

# --- site: build the API guides (docs-site/, ADR-0016) into /site/guides ---
# The output is static files, the same on every platform, so this stage runs on the
# build machine's own platform, never under emulation in a multi-platform release.
FROM --platform=$BUILDPLATFORM ${PYTHON_IMAGE} AS site
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

ENV UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/site/.venv

WORKDIR /src

# The runtime dependencies (build.py reads the source registry) and the docs group.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-default-groups --group docs --no-install-project

COPY README.md ./
COPY src ./src
COPY docs-site ./docs-site
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-default-groups --group docs \
    && /site/.venv/bin/python docs-site/build.py --out /site/guides

# --- build: install the locked dependencies and the package into /app/.venv ---
FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /src

# Dependencies first, so a code-only change reuses this layer.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY README.md ./
COPY src ./src
# The built guides and web app become package data, served at /guides and /app.
COPY --from=site /site/guides ./src/lawc/api/guides
COPY --from=web /src/src/lawc/api/webapp ./src/lawc/api/webapp
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable

# --- runtime: the virtualenv and a non-root user, nothing else ---
FROM ${PYTHON_IMAGE} AS runtime

LABEL org.opencontainers.image.source="https://github.com/johnmathews/law-collector" \
      org.opencontainers.image.description="law-collector: collects law documents from official portals"

RUN groupadd --system --gid 10001 lawc \
    && useradd --system --uid 10001 --gid lawc --no-create-home --shell /usr/sbin/nologin lawc \
    # The agent gate (ADR-0021) runs as a user of its own. It shares only its group with the
    # worker, for the socket in this folder; a new named volume takes over the folder's rights.
    && useradd --system --uid 10002 --gid lawc --no-create-home --shell /usr/sbin/nologin lawc-gate \
    && install -d -o lawc-gate -g lawc -m 0750 /run/agent-gate

# The `docker` program, for the agent gate. Without Docker's socket it can do nothing, and
# only the gate gets that (deploy/compose.agent-gate.yml).
COPY --from=docker:29.0.1-cli /usr/local/bin/docker /usr/local/bin/docker

COPY --from=build /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
# Migrations ship in the image: `docker run --entrypoint alembic IMAGE upgrade head`.
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
USER lawc:lawc

# 8000: the API (with /healthz and /metrics); 9100: the worker's /metrics.
EXPOSE 8000 9100

ENTRYPOINT ["python", "-m", "lawc"]
CMD ["api"]

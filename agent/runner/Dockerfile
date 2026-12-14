# syntax=docker/dockerfile:1
# The repair agent's runner (docs/repair-agent.md §3). Build from the repository root:
#   docker build -f agent/runner/Dockerfile .
# Two environments: /opt/runner holds the Claude Agent SDK (and the Claude Code program it
# bundles), /opt/lawc holds law-collector's locked dependencies, for `lawc replay` on the
# bundle's code. The sandbox runs it with no network, read-only, as a non-root user.
ARG PYTHON_IMAGE=python:3.13-slim-trixie

FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /build/lawc
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=/opt/lawc uv sync --frozen --no-dev --no-install-project

WORKDIR /build/runner
COPY agent/runner/pyproject.toml agent/runner/uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    UV_PROJECT_ENVIRONMENT=/opt/runner uv sync --frozen --no-dev --no-install-project

FROM ${PYTHON_IMAGE} AS runtime

LABEL org.opencontainers.image.source="https://github.com/johnmathews/law-collector" \
      org.opencontainers.image.description="law-collector: the repair agent's sandboxed runner"

COPY --from=build /opt/lawc /opt/lawc
COPY --from=build /opt/runner /opt/runner
COPY agent/runner/agent_runner /opt/agent/agent_runner

# The bundle and the egress socket are mounted read-only, the workspace and the home
# folder are in-memory filesystems; these are the mount points.
RUN mkdir -p /bundle /workspace /home/agent /run/egress \
    && chmod 1777 /workspace /home/agent

ENV PYTHONPATH=/opt/agent \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/agent \
    LAWC_PYTHON=/opt/lawc/bin/python

USER 10001:10001
WORKDIR /workspace
CMD ["/opt/runner/bin/python", "-m", "agent_runner"]

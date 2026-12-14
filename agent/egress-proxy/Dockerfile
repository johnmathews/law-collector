# syntax=docker/dockerfile:1
# The repair agent's egress proxy (docs/repair-agent.md §4): Python's standard library and
# one file, nothing else. The sandbox runs it as the worker's user, read-only, with every
# capability dropped, and mounts the API key's file at /run/secrets/anthropic_api_key.
ARG PYTHON_IMAGE=python:3.13-slim-trixie
FROM ${PYTHON_IMAGE}

LABEL org.opencontainers.image.source="https://github.com/johnmathews/law-collector" \
      org.opencontainers.image.description="law-collector: the repair agent's egress proxy"

# The socket's folder. A new session volume copies this mode, so any user can bind there.
RUN mkdir -p /run/egress && chmod 1777 /run/egress

COPY proxy.py /app/proxy.py

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

USER 10001:10001
ENTRYPOINT ["python", "/app/proxy.py"]

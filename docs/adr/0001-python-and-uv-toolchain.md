# ADR-0001: Python 3.13 with uv, ruff, mypy, pytest and coverage

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records the language and the development tools law-collector is built with.

## 1. Context

The owner's global rule for every project fixes the language and most of the tools: Python 3.13, uv for dependency management, pytest for tests and coverage for measuring them. A new project also needs a linter and a type checker, which the rule leaves open.

## 2. Decision

- **Python 3.13** for every component: collectors, pipeline, API, healer and scripts.
- **uv** creates the virtual environment, resolves and locks dependencies in `uv.lock`, and runs every command (`uv run ...`). It replaces pip, venv and pip-tools.
- **ruff** lints and formats the code.
- **mypy** type-checks in strict mode on `src/`. Every function signature carries type annotations.
- **pytest** runs the tests and **coverage** measures them, in CI on every pull request.

## 3. Consequences

- CI and the Docker image install from `uv.lock`, so a build on the home server uses the same versions as a developer's machine.
- Strict typing costs a little time on new code. It pays back in the collectors and the pipeline, where parsed values pass through several layers before they reach a client.
- Every library law-collector depends on must support Python 3.13.

## 4. Alternatives considered

None were weighed. The owner's rule fixes Python, uv, pytest and coverage. ruff and mypy are the common defaults for a new Python project, and nothing in the M1 scope argues for anything else.

# law-collector developer commands. `make help` lists them.
# The local stack's data lives in named Docker volumes; `make down` keeps it.

COMPOSE ?= docker compose
WAIT_TIMEOUT ?= 300
# What `make check` compares your change with.
BASE ?= origin/main

.DEFAULT_GOAL := help

.PHONY: help install check lint ruff typecheck format test test-serial docs-check up down ps logs migrate

help: ## List the targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-10s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Create .venv and install locked dependencies
	uv sync --frozen

check: ## What CI runs for your change: docs gates only if docs-only, else everything in parallel
	@scope=$$(python3 scripts/change_scope.py --base $(BASE) --worktree) || exit $$?; \
	echo "change scope against $(BASE): $$scope"; \
	if [ "$$scope" = docs ]; then \
		$(MAKE) --no-print-directory docs-check; \
	else \
		$(MAKE) --no-print-directory -j 4 --output-sync=target ruff typecheck test docs-check; \
	fi

lint: ruff typecheck ## All static checks: ruff and mypy (in parallel with make -j)

ruff: ## Lint and check formatting with ruff
	uv run ruff check .
	uv run ruff format --check .

typecheck: ## Type-check with mypy (strict)
	uv run mypy

format: ## Fix lint findings that ruff can fix, and format the code
	uv run ruff check --fix .
	uv run ruff format .

test: ## Run the tests with coverage, across every CPU (pytest-xdist)
	uv run pytest -n auto

test-serial: ## Run the tests in one process (easier to debug)
	uv run pytest

docs-check: ## The docs gates: links and anchors (needs lychee), status stamps, ADR digest
	@if command -v lychee >/dev/null 2>&1; then \
		lychee --config lychee.toml --include-fragments --no-progress './**/*.md'; \
	else \
		echo "docs-check: lychee is not installed, so links were not checked (brew install lychee)." >&2; \
	fi
	python3 scripts/check_doc_stamps.py
	python3 scripts/check_adr_digest.py

.env:
	@cp .env.example .env
	@echo "Created .env from .env.example (local-only values)."

up: .env ## Build and start the local stack; wait until every service is healthy
	$(COMPOSE) up --build --detach --wait --wait-timeout $(WAIT_TIMEOUT)
	@$(COMPOSE) ps

down: ## Stop the local stack (keeps the data volumes)
	$(COMPOSE) down

ps: ## Show the local stack's services and their health
	$(COMPOSE) ps --all

logs: ## Follow the local stack's logs
	$(COMPOSE) logs --follow

migrate: ## Apply database migrations (alembic upgrade head)
	@if [ ! -f alembic.ini ]; then \
		echo "make migrate: there are no migrations yet. W3 adds alembic.ini and migrations/." >&2; \
		exit 1; \
	fi
	uv run alembic upgrade head

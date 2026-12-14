# law-collector developer commands. `make help` lists them.
# The local stack's data lives in named Docker volumes; `make down` keeps it.

COMPOSE ?= docker compose
WAIT_TIMEOUT ?= 300

.DEFAULT_GOAL := help

.PHONY: help install lint ruff typecheck format test up down ps logs migrate

help: ## List the targets
	@awk 'BEGIN {FS = ":.*## "} /^[a-z-]+:.*## / {printf "  %-10s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Create .venv and install locked dependencies
	uv sync --frozen

lint: ruff typecheck ## All static checks: ruff, then mypy

ruff: ## Lint and check formatting with ruff
	uv run ruff check .
	uv run ruff format --check .

typecheck: ## Type-check with mypy (strict)
	uv run mypy

format: ## Fix lint findings that ruff can fix, and format the code
	uv run ruff check --fix .
	uv run ruff format .

test: ## Run the tests with coverage
	uv run pytest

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

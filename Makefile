# PRGuard developer entry points. Everything runs through uv so the committed
# lockfile is the single source of dependency truth.

UV ?= uv
COMPOSE ?= docker compose -f docker-compose.test.yml
SANDBOX_IMAGE ?= prguard-sandbox:local
DEPS_IMAGE ?= prguard-deps:local

.DEFAULT_GOAL := help
.PHONY: help install fmt lint type test test-integration test-docker check services-up services-down services-logs sandbox-image

help:
	@echo "install  install locked dependencies into .venv"
	@echo "fmt      format and auto-fix"
	@echo "lint     ruff format check + ruff lint"
	@echo "type     mypy (strict)"
	@echo "test     pytest, fast tier only"
	@echo ""
	@echo "services-up     start PostgreSQL and Redis for the heavier tiers"
	@echo "services-down   stop them and discard their data"
	@echo "services-logs   tail the service logs"
	@echo "test-integration  pytest, integration tier (needs services-up)"
	@echo ""
	@echo "sandbox-image   build the sandbox and dependency images"
	@echo "test-docker     pytest, docker tier (needs sandbox-image)"
	@echo ""
	@echo "check    lint + type + test"

install:
	$(UV) sync --locked

fmt:
	$(UV) run ruff format .
	$(UV) run ruff check . --fix

lint:
	$(UV) run ruff format --check .
	$(UV) run ruff check .

type:
	$(UV) run mypy

test:
	$(UV) run pytest

# Waits for both healthchecks, so the next command can assume the services are usable. The
# timeout matters in CI: without it a service that never reports healthy is waited on until
# the job's own timeout, turning a two-minute failure into a fifteen-minute one.
services-up:
	$(COMPOSE) up -d --wait --wait-timeout 120

services-down:
	$(COMPOSE) down -v --remove-orphans

services-logs:
	$(COMPOSE) logs -f

# Overrides the default marker filter from pyproject; the fast tier excludes this tier.
test-integration:
	$(UV) run pytest -m integration -o addopts=""

# Both targets come from one Dockerfile so they share a base digest. Wheels are ABI-specific,
# and a dependency installed against one CPython build and imported by another fails at
# import time in a way that looks like the pull request's fault.
sandbox-image:
	docker build --target deps    -t $(DEPS_IMAGE)    -f app/sandbox/Dockerfile.sandbox app/sandbox
	docker build --target sandbox -t $(SANDBOX_IMAGE) -f app/sandbox/Dockerfile.sandbox app/sandbox

test-docker:
	PRGUARD_SANDBOX_IMAGE=$(SANDBOX_IMAGE) PRGUARD_DEPS_IMAGE=$(DEPS_IMAGE) \
	$(UV) run pytest -m docker -o addopts=""

check: lint type test

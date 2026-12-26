# PRGuard developer entry points. Everything runs through uv so the committed
# lockfile is the single source of dependency truth.

UV ?= uv

.DEFAULT_GOAL := help
.PHONY: help install fmt lint type test check

help:
	@echo "install  install locked dependencies into .venv"
	@echo "fmt      format and auto-fix"
	@echo "lint     ruff format check + ruff lint"
	@echo "type     mypy (strict)"
	@echo "test     pytest, fast tier only"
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

check: lint type test

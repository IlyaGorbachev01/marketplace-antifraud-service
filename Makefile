.PHONY: lint format check test run

lint:
	uv run ruff check --fix src/ bin/

format:
	uv run ruff format src/ bin/

check: lint format

test:
	uv run pytest tests/ -v

run:
	uv run python -m bin.api

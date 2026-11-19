.PHONY: install secrets env network build up up-artifacts up-knowledge up-mongo migrate-to-mongo test-mongo down logs ps migrate fmt lint typecheck imports test check

install:
	uv sync

secrets:
	uv run python deploy/gen_secrets.py

env:
	@test -f .env || cp .env.example .env

network:
	docker network inspect litellm_default >/dev/null 2>&1 || docker network create litellm_default

build:
	docker compose build

up: secrets env network
	docker compose up -d --build

up-artifacts: secrets env network
	docker compose -f compose.yaml -f compose.artifacts.yaml up -d --build

up-knowledge: secrets env network
	docker compose -f compose.yaml -f compose.artifacts.yaml --profile knowledge up -d --build

up-mongo: secrets env network
	docker compose -f compose.yaml -f compose.mongo.yaml up -d --build

# Copy Postgres into MongoDB, then verify counts and audit chains (stop writers first; see the runbook).
migrate-to-mongo:
	docker compose -f compose.yaml -f compose.mongo.yaml run --rm hub-migrate agent-hub migrate-to-mongo

# Live MongoDB backend tests against the dev replica set started by `make up-mongo`.
MONGO_TEST_URL ?= mongodb://127.0.0.1:27018/?directConnection=true
test-mongo:
	HUB_TEST_MONGO_URL="$(MONGO_TEST_URL)" uv run pytest tests/integration/test_mongo_backend.py -v

down:
	docker compose down

logs:
	docker compose logs -f hub-api hub-worker hub-tool-executor

ps:
	docker compose ps

migrate:
	docker compose run --rm hub-migrate

fmt:
	uv run ruff format src tests
	uv run ruff check --fix src tests

lint:
	uv run ruff format --check src tests
	uv run ruff check src tests

typecheck:
	uv run mypy

imports:
	uv run lint-imports

test:
	uv run pytest

check: lint typecheck imports test

.PHONY: init demo demo-stop test lint frontend migrate
init:
	sh scripts/init-env.sh

demo:
	docker compose -f compose.demo.yaml up -d --wait --build
	@echo 'http://127.0.0.1:18080'

demo-stop:
	docker compose -f compose.demo.yaml down

migrate:
	docker compose run --rm migrate

test:
	uv run --locked pytest -q

lint:
	uv run --locked ruff check .
	uv run --locked ruff format --check .

frontend:
	cd frontend && npm ci && npm run typecheck && npm test && npm run build

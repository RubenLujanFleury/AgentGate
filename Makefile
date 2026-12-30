.PHONY: sync test lint typecheck imports check run docker-build observability-up

# Tempo mode for observability-up: monolithic (one process, default) or distributed (adds Kafka).
TEMPO_MODE ?= monolithic

sync:
	uv sync

test:
	uv run pytest

lint:
	uv run ruff check .

typecheck:
	uv run mypy

imports:
	uv run lint-imports

check: lint typecheck imports test

run:
	uv run python -m agentgate

# Starts the observability profile with the chosen Tempo mode. Example:
#   TEMPO_MODE=distributed make observability-up
observability-up:
	@case "$(TEMPO_MODE)" in monolithic|distributed) ;; \
		*) echo "TEMPO_MODE must be monolithic or distributed, got '$(TEMPO_MODE)'" >&2; exit 1 ;; esac
	docker compose --profile observability --profile tempo-$(TEMPO_MODE) up -d

# Multi-arch build. Multi-platform builds need --push to a registry, or a
# per-platform --load, because Docker can't load a multi-arch image locally.
docker-build:
	docker buildx build --platform linux/amd64,linux/arm64 \
		--build-arg GIT_COMMIT=$$(git rev-parse --short HEAD) \
		-t agentgate:dev .

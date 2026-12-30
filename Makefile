.PHONY: sync test lint typecheck imports check run docker-build observability-up

# Tempo mode for observability-up: monolithic (one process, default) or distributed (adds Kafka).
# Precedence: the shell environment, then TEMPO_MODE in .env, then monolithic.
ENV_TEMPO_MODE := $(shell sed -n 's/^TEMPO_MODE=//p' .env 2>/dev/null | tr -d '"\r' | tail -n 1)
TEMPO_MODE ?= $(if $(ENV_TEMPO_MODE),$(ENV_TEMPO_MODE),monolithic)

# Tempo addresses for Grafana (query) and the Collector (OTLP). Monolithic has one `tempo` service;
# distributed has query-frontend and distributor. Set here, not read from .env.
ifeq ($(TEMPO_MODE),distributed)
TEMPO_QUERY_URL ?= http://query-frontend:3200
TEMPO_OTLP_ENDPOINT ?= distributor:4318
else
TEMPO_QUERY_URL ?= http://tempo:3200
TEMPO_OTLP_ENDPOINT ?= tempo:4318
endif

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
	TEMPO_QUERY_URL=$(TEMPO_QUERY_URL) TEMPO_OTLP_ENDPOINT=$(TEMPO_OTLP_ENDPOINT) \
		docker compose --profile observability --profile tempo-$(TEMPO_MODE) up -d

# Multi-arch build. Multi-platform builds need --push to a registry, or a
# per-platform --load, because Docker can't load a multi-arch image locally.
docker-build:
	docker buildx build --platform linux/amd64,linux/arm64 \
		--build-arg GIT_COMMIT=$$(git rev-parse --short HEAD) \
		-t agentgate:dev .

# Architecture decision records

One file per decision. Numbers are assigned in the order decisions are made, not
reserved in advance, so check this index for what each ADR covers.

| ADR | Title | Status | Related change |
|---|---|---|---|
| [0001](0001-vm-and-compose.md) | One VM running Docker Compose, not a managed platform | Accepted, superseded in part by 0011 (deployment target) | Week 1 deploy setup (`compose.yaml`, `Dockerfile`, `deploy/Caddyfile`) |
| [0002](0002-httpx-for-backend-calls.md) | httpx for upstream model calls | Accepted | Anthropic adapter (`src/agentgate/backends/anthropic.py`), `pyproject.toml` |
| [0003](0003-openai-chat-completions-as-primary-ingress.md) | OpenAI chat completions as the primary ingress | Accepted | Week 2 ingress order (`api/openai/`), Anthropic ingress secondary (Week 4) |
| [0004](0004-static-gateway-api-key-auth.md) | A static gateway API key, sent as a bearer token | Accepted | Week 2 auth (`api/openai/auth.py`, `GATEWAY_API_KEY`); superseded by per-key auth in Week 7 |
| [0005](0005-stream-normalization.md) | Stream normalization: provider streams become core events, then OpenAI SSE | Accepted | Streaming (`core/stream.py`, `backends/*.stream`, `api/openai/streaming.py`) |
| [0006](0006-stream-failure-cancel-and-partial-policy.md) | Stream failure, cancel, and partial-usage policy | Accepted | Stream policies (`api/openai/streaming.py`, `api/openai/routes.py`, ledger `partial` and time to first token) |
| [0007](0007-one-model-per-request-no-model-fallback.md) | One model per request, no model fallback | Accepted | Served-model check (`api/openai/routes.py`), fallback (`resilience/retry.py`) |
| [0008](0008-timeouts-and-outcomes.md) | Timeouts and ledger outcomes | Accepted | Timeout codes (`api/openai/errors.py`, `api/openai/streaming.py`), ledger `outcome` (`storage/migrations/0002_outcome.sql`) |
| [0009](0009-defer-anthropic-ingress.md) | Defer the Anthropic-format ingress | Accepted | Anthropic ingress (`/v1/messages`) postponed; ADR 0003's secondary ingress not built yet |
| [0010](0010-trace-content-retention-and-session-state.md) | Trace content capture, retention, and shared session state | Accepted | Content capture, retention, and Redis session state (`CONTENT_CAPTURE`, `TRACE_RETENTION`, `METRICS_RETENTION`, `SESSION_STORE`, `REDIS_URL`), Redis in `compose.yaml` |
| [0011](0011-observability-stack.md) | Observability stack and an off switch | Accepted | OpenTelemetry in the gateway, Collector, Grafana Tempo with S3-compatible object storage, Prometheus, Grafana, `OBSERVABILITY` switch and the `observability` Compose profile |
| [0012](0012-conversation-fingerprint.md) | Conversation fingerprint: canonical form, lookup, and single claim | Accepted | Conversation identity (`src/agentgate/` fingerprint module, Redis `GETDEL` claim, issue #57) |

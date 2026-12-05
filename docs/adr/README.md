# Architecture decision records

One file per decision. Numbers are assigned in the order decisions are made, not
reserved in advance, so check this index for what each ADR covers.

| ADR | Title | Status | Related change |
|---|---|---|---|
| [0001](0001-vm-and-compose.md) | One VM running Docker Compose, not a managed platform | Accepted | Week 1 deploy setup (`compose.yaml`, `Dockerfile`, `deploy/Caddyfile`) |
| [0002](0002-httpx-for-backend-calls.md) | httpx for upstream model calls | Accepted | Anthropic adapter (`src/agentgate/backends/anthropic.py`), `pyproject.toml` |
| [0003](0003-openai-chat-completions-as-primary-ingress.md) | OpenAI chat completions as the primary ingress | Accepted | Week 2 ingress order (`api/openai/`), Anthropic ingress secondary (Week 4) |

# AgentGate

An LLM gateway: one HTTP API in front of several model backends, with routing,
resilience, rate limits, and an eval harness that gates changes in CI.

Status: health endpoints, the OpenAI-format chat and models routes (with streaming
and tool calls), gateway API key auth, and two backends (Anthropic and
OpenAI-compatible, selected by `BACKEND`) are in place. Routing, retries and
fallback, the Anthropic-format endpoint, per-key auth, and pricing are not built yet.

## Layout

```
src/agentgate/   application code (api/, config.py, ...)
tests/           unit tests (mirror src/agentgate)
deploy/          Caddy config for the VM
docs/            architecture notes and ADRs
```

## Configuration

The app reads these environment variables at startup and refuses to start if a
required one is missing or empty.

| Variable | Required | Purpose |
|---|---|---|
| `GATEWAY_API_KEY` | yes | A secret you choose. Clients must send it as `Authorization: Bearer <key>`. |
| `DATABASE_URL` | yes | Postgres connection string. |
| `AGENTGATE_COMMIT_HASH` | yes | Commit the image was built from. `GET /version` returns it. |
| `BACKEND` | no | `anthropic` (default) or `openai_compat` (OpenAI, OpenRouter, or Ollama). |
| `ANTHROPIC_API_KEY` | for `anthropic` | Your Anthropic key. The gateway uses it to call Claude. Never sent to clients. |
| `OPENAI_COMPAT_BASE_URL` | for `openai_compat` | Base URL of the endpoint, including `/v1`. |
| `OPENAI_COMPAT_API_KEY` | no | Key for that endpoint. Leave it empty for Ollama. |
| `FALLBACK_BACKEND` | no | `anthropic` or `openai_compat`. Tried when the `BACKEND` keeps failing before the first streamed chunk. Needs that backend's variables above. |
| `SERVED_MODELS` | no | Comma-separated model names to list on `GET /v1/models`. A request for any other model gets a 404 with the code `model_not_found`, before any upstream call. Default: `claude-haiku-5-5`. |
| `TRACE_HASH_KEY` | when `OBSERVABILITY=on` (the default) | A secret string that keys the conversation fingerprints. Changing it starts new conversation IDs. The gateway will not start with observability on and this unset. |

Generate a gateway key:

```
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

Copy `.env.example` to `.env` and fill in the values. `.env` is gitignored.

## Development

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/).

```
uv sync          # install dependencies
make check       # lint, types, import rules, tests
```

To run the server, the variables must be in your shell. `make run` does not
read `.env`, so load it first (Git Bash or WSL):

```
set -a; source .env; set +a
make run         # serve on http://0.0.0.0:8000
```

With Docker: `cp .env.example .env`, fill in the values, then `docker compose up`.

To use a local model instead of Claude, set these in `.env`:

```
BACKEND=openai_compat
OPENAI_COMPAT_BASE_URL=http://ollama:11434/v1
SERVED_MODELS=llama3.2
```

Then start the `local-models` profile and pull the model once:

```
docker compose --profile local-models up -d
docker compose exec ollama ollama pull llama3.2
```

## Using the gateway

Every request to `/v1/chat/completions` and `/v1/models` needs the gateway key.
`/health` and `/version` are open.

Send a chat request (OpenAI format, served by Claude):

```
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer $GATEWAY_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "claude-haiku-5-5", "messages": [{"role": "user", "content": "Say hi"}]}'
```

List the served models:

```
curl http://localhost:8000/v1/models -H "Authorization: Bearer $GATEWAY_API_KEY"
```

Any OpenAI SDK works by setting its base URL to `http://<host>:8000/v1` and its
API key to your gateway key.

Served models: set by `SERVED_MODELS` (default `claude-haiku-5-5`). A request naming any other model gets a 404 (`model_not_found`), so add every model clients will use to this list.

Every response carries an `x-request-id` header, and the server logs one line per request.

## Errors

Errors use the OpenAI error shape: `{"error": {"message", "type", "code"}}`.

- `401 invalid_api_key`: the `Authorization` header is missing, not `Bearer`, or has the wrong key.
- `400`: a request field is invalid or unsupported. The message names the field.
- Upstream status codes (such as `429`) pass through.
- `504 backend_timeout`: the upstream call timed out (connect, pool, read or write).
- `502`: other backend failures.

## Endpoints

- `GET /health`: liveness.
- `GET /version`: the commit hash the image was built from.
- `POST /v1/chat/completions`: chat completion, OpenAI format. Requires the gateway key.
- `GET /v1/models`: lists the served models. Requires the gateway key.

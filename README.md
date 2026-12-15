# AgentGate

An LLM gateway: one HTTP API in front of several model backends, with routing,
resilience, rate limits, and an eval harness that gates changes in CI.

Status: Week 2 in progress. Health endpoints, the OpenAI-format chat and models
routes, and gateway API key auth are in place. Routing, more backends, and the
rest arrive week by week; see `CHANGELOG.md`.

## Layout

```
src/agentgate/   application code (api/, config.py, ...)
tests/           unit tests (mirror src/agentgate)
deploy/          Caddy config for the VM
docs/            architecture notes and ADRs
```

## Configuration

The app reads these environment variables at startup and refuses to start if
any is missing.

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Your Anthropic key. The gateway uses it to call Claude. Never sent to clients. |
| `GATEWAY_API_KEY` | A secret you choose. Clients must send it as `Authorization: Bearer <key>`. |
| `DATABASE_URL` | Postgres connection string. |
| `AGENTGATE_COMMIT_HASH` | Commit the image was built from. `GET /version` returns it. |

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

Served models: `claude-haiku-5-5`.

Every response carries an `x-request-id` header, and the server logs one line per request.

## Errors

Errors use the OpenAI error shape: `{"error": {"message", "type", "code"}}`.

- `401 invalid_api_key`: the `Authorization` header is missing, not `Bearer`, or has the wrong key.
- `400`: a request field is invalid or unsupported. The message names the field.
- Upstream status codes (such as `429`) pass through.
- `502`: other backend failures.

## Endpoints

- `GET /health`: liveness.
- `GET /version`: the commit hash the image was built from.
- `POST /v1/chat/completions`: chat completion, OpenAI format. Requires the gateway key.
- `GET /v1/models`: lists the served models. Requires the gateway key.

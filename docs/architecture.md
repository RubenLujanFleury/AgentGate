# Architecture

Status: current through the stream policies. The OpenAI-format edge, the internal
core types, the Anthropic backend, the request ledger, and streaming (with its
failure and cancel policy), and retries with one fallback before the first chunk
(`resilience/`), exist. Routing, tools, and the Anthropic-format edge come in later
changes.

The full design is in `Planning Docs/gateway-plan.md` (section 3, architecture)
and the module-by-module allowed-imports table in section 6B. The import rules
are enforced in CI by the `import-linter` contracts in `pyproject.toml`.

## Layers

Dependencies point inward: HTTP at the edge, logic in the middle, adapters at
the outside. Config is passed into constructors, never read from module globals.

| Package | What it holds | May import |
|---|---|---|
| `api/` | FastAPI app, middleware, the OpenAI wire schemas, translation, routes, errors, key auth | `core`, `storage`, `backends.base` (the protocol only), `config` |
| `core/` | Internal request, response, message, and error types | pydantic and the standard library only |
| `backends/` | Provider adapters: Anthropic, OpenAI-compatible (both httpx), and the scripted fake. Adapters take their key and base URL as arguments. | `core` |
| `backends/registry.py` | Builds the adapter that `BACKEND` names. The only module that knows every adapter. | `core`, `config`, the adapters |
| `storage/` | The request ledger: protocol, in-memory and Postgres implementations, migrations | `core` |
| `resilience/` | Retries and the fallback backend, before the first chunk | `core`, `config`, `backends.base` (the protocol only) |
| `config.py` | Settings loaded from environment variables | nothing from the app |

`core/` and `backends/` must not import `api/`, and `storage/` must not either.

## Request path (chat completions)

1. The request ID middleware assigns an ID and stores it on the request.
2. The bearer key check runs. A missing or wrong key returns 401 and stops here.
3. The body parses into OpenAI wire types. Fields the gateway does not support return 400 and name the field.
4. The wire request translates to a core `Request`.
5. The configured backend (`BACKEND`: `anthropic` or `openai_compat`) completes it and returns a core `Response`. Retries and the fallback (`resilience/retry.py`) wrap this call until the first chunk. Up to 3 tries on the backend for a failure with no status, a 429, or a 5xx. Then `FALLBACK_BACKEND`, if set, gets the same tries with the same model name. A timeout is never retried or failed over: it reaches the client at once. If the fallback fails or cannot take the request, the client gets the primary's error. A request for a model not in `SERVED_MODELS` fails before any upstream call with a 404 and the code `model_not_found` (ADR 0007).
6. The core response translates back to the OpenAI wire shape.
7. A ledger row is written, whether the request succeeded or failed.

Errors from the backend are mapped to the OpenAI envelope in one place
(`api/openai/errors.py`). Upstream 4xx and 5xx statuses pass through; other
failures return 502. An upstream timeout returns 504 with the code `backend_timeout`.

## Request ledger

One `LedgerRow` per chat request, stored in Postgres (`storage/postgres.py`,
schema in `storage/migrations/0001_ledger.sql`). The app uses the Postgres
ledger; the in-memory ledger is for tests. Requests that fail auth or body
validation do not reach the route and write no row. A request that was retried or failed
over has one row. Its tokens are the sum of the usage every attempt reported, including
attempts that failed, so no attempt is dropped or counted twice. `backend` names the last
backend tried, and `fallback_used` is set when the fallback was tried. When the fallback
also fails, `backend` is the fallback (it was billed) and `status` is the error the client got
from the primary. Cost is empty until pricing
exists. Time to first token is set for streamed replies. `partial` is set when a
stream was cut short by an upstream failure, a client disconnect, or a stalled
client (ADR 0006).

`outcome` (migration `0002_outcome.sql`, nullable text) gives the reason where the status
does not. `error` marks an agent timeout: the client stalled, and the gateway cut the stream
and logged `agent timed out` at WARNING. Its status is 499 and `partial` is set, as for any
cut. Every other row has no outcome, including a plain client disconnect, which stays 499
with `outcome` NULL. Rows written before migration 0002 have no outcome.

Upstream timeouts (connect, pool, read, write) are never retried or failed over. Before the
first chunk they answer 504 with the code `backend_timeout`, and the row status is 504. After
the first chunk the status is already sent as 200, so the stream ends with an error object
whose code is `backend_timeout`, and the row status is 502.

## Decisions

- ADR 0002: httpx for upstream model calls.
- ADR 0003: OpenAI chat completions as the primary ingress.
- ADR 0004: a static gateway API key, to be replaced by per-key auth in Week 7.
- ADR 0005: streams are normalized to core events, then written as OpenAI SSE.
- ADR 0006: mid-stream failure, client disconnect, slow client, and partial usage policy.
- ADR 0007: one model per request, no model fallback.

Updated each week; the final version lands in Week 12.

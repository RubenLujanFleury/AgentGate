# Architecture

Status: current through the stream policies (PR #26). Built: the OpenAI-format edge
(`POST /v1/chat/completions`, `GET /v1/models`), the internal core types, two backends
(Anthropic and OpenAI-compatible) selected by `BACKEND`, tool calls on chat completions,
streaming with its failure and cancel policy, and the request ledger. Not built yet:
routing, retries and fallback, the Anthropic-format edge (`POST /v1/messages`), per-key
auth, and pricing.

`make check` runs `import-linter`, which enforces four contracts in `pyproject.toml`:
`config` stays off FastAPI and `api`; `core` and `backends` stay off `api`; `storage`
stays off `api`; and the two backend adapters do not import each other. The rest of
the layer table below is the intended design and is not checked.

## Layers

Dependencies point inward: HTTP at the edge, logic in the middle, adapters at
the outside. Config is passed into constructors, never read from module globals.

| Package | What it holds | May import |
|---|---|---|
| `api/` | FastAPI app, middleware, the OpenAI wire schemas, translation, routes, streaming writer, errors, key auth | `core`, `storage`, `backends.base` (the protocol only), `config` |
| `core/` | Internal request, response, message, error, and stream event types (`stream.py`) | pydantic and the standard library only |
| `backends/` | Provider adapters: `anthropic.py` and `openai_compat.py` (both httpx), and the scripted `fake.py`. Adapters take their key and base URL as arguments. `sse.py` splits upstream `data:` lines. | `core` |
| `backends/registry.py` | Builds the adapter that `BACKEND` names. The only module that knows every adapter. | `core`, `config`, the adapters |
| `storage/` | The request ledger: protocol, in-memory and Postgres implementations, migrations | `core` |
| `config.py` | Settings loaded from environment variables | nothing from the app |

`core/` and `backends/` must not import `api/`, and `storage/` must not either.
The two adapters do not import each other.

## Request path (chat completions)

1. The request ID middleware assigns an ID and stores it on the request.
2. The bearer key check runs. A missing or wrong key returns 401 and stops here.
3. The body parses into OpenAI wire types. A body that fails parsing returns 400 and names the field, and writes no ledger row.
4. The wire request translates to a core `Request`. `tool_choice` other than `auto` and `stream_options` without `stream: true` are rejected here with 400, and that 400 is written to the ledger like any other request that reaches the route.
5. The configured backend completes it. Without `stream: true`, `complete()` returns a core `Response`. With it, `stream()` returns core stream events (see Streaming below).
6. The core response translates back to the OpenAI wire shape. Tool calls come back as `tool_calls` on the message.
7. A ledger row is written, whether the request succeeded or failed. A stream that fails before its first content is recorded like a non-streamed request. A stream that has started writes its row when it ends (see Streaming).

Errors from the backend are mapped to the OpenAI envelope in one place
(`api/openai/errors.py`). Upstream 4xx and 5xx statuses pass through; other
failures return 502.

## Backends

`BACKEND` picks one adapter per process. `anthropic` needs `ANTHROPIC_API_KEY`.
`openai_compat` needs `OPENAI_COMPAT_BASE_URL` (including the version path, for example
`https://api.openai.com/v1`), and takes an optional `OPENAI_COMPAT_API_KEY`. The
registry raises at startup if the chosen backend's settings are missing.

### `openai_compat`

One adapter for any endpoint that speaks `POST {base_url}/chat/completions`. The module
docstring names OpenAI, OpenRouter, and Ollama. Ollama needs no key, so no
`Authorization` header is sent when the key is unset.

- `complete()` sends one request. A transport error or timeout becomes a `BackendError`
  with no status (502). A non-2xx reply becomes a `BackendError` with the upstream status.
  A 4xx or 5xx status passes through; any other non-2xx status (such as a 3xx) becomes 502.
  A reply that is not JSON, or lacks the expected fields, is an error.
- `stream()` sends the same request with `stream: true` and `stream_options.include_usage`.
  The HTTP call opens on the first event that is read. A non-2xx reply before the stream
  opens raises `BackendError`. A transport error before the stream opens also raises
  `BackendError`. After it opens, a transport error becomes an `ErrorEvent`.
- Each upstream chunk becomes core events. Text becomes `TextDelta`. A tool call's first
  sighting of an index becomes `ToolCallStart`, and its argument text becomes
  `ToolCallArgumentsDelta`. A `usage` object becomes `UsageEvent`. `finish_reason` becomes
  `FinishEvent`, with `stop`, `length`, and `tool_calls` mapped and any other reason mapped to `None`.
- Tool-call indexes are passed through from the upstream's `tool_calls[].index` unchanged.
  The core model expects them to count from 0 in start order. This holds for upstreams that
  number them that way, which the adapter assumes and does not check.
- A tool that streams no arguments gets an empty `{}` argument delta when the finish reason
  is `tool_calls`, so the client receives JSON text. With `stop` or `length` it gets no such
  delta, and its arguments stay empty.
- An upstream chunk with an `error` field, or `finish_reason: "error"` (OpenRouter sends this
  when its provider fails mid-reply), becomes an `ErrorEvent`. A chunk that cannot be parsed
  becomes an `ErrorEvent` too.
- A `[DONE]` line ends the stream. If the stream ends without a finish, the core layer
  supplies an `ErrorEvent`.
- The HTTP timeout is 30 seconds for each network operation (connect, read, write, and pool
  wait), not a limit on the whole call, so a stream that keeps sending can run longer. The
  registry does not pass a different value, and there is no setting for it.

### `anthropic`

Calls the Anthropic Messages API over httpx. Its stream translator numbers tool calls
itself, from 0 in the order each call starts, and maps the provider's content-block index
to that number. It reports token counts from `message_start` and `message_delta` as they
arrive.

## Streaming

Streaming runs on `POST /v1/chat/completions` when the body has `stream: true`. The
backend's events are written as OpenAI `chat.completion.chunk` server-sent events. No
provider bytes reach the client.

### Stream events (`core/stream.py`)

Every backend's `stream()` yields these. They import only pydantic and the standard library.

| Event | Fields | Meaning |
|---|---|---|
| `TextDelta` | `text` | A piece of reply text |
| `ToolCallStart` | `index`, `id`, `name` | A tool call begins. `index` counts tool calls from 0. |
| `ToolCallArgumentsDelta` | `index`, `arguments` | A fragment of JSON text. Fragments for one index join, in order, into one object. |
| `UsageEvent` | `usage` | Token totals for the whole request so far, not a delta. The Anthropic adapter sends one at `message_start` and another at `message_delta`, so more than one can come before the finish. The writer uses the last one it saw. |
| `FinishEvent` | `finish_reason` | A clean end. `None` when the provider's reason has no core equivalent. |
| `ErrorEvent` | `message` | The stream failed after it opened. The message is safe to show a client. |

`end_with_terminal` wraps each adapter's stream. It holds back a `FinishEvent` until the
source ends, because some providers send usage after the finish. It then emits exactly one
terminal event, last: the finish, or an `ErrorEvent` if the source ended without one.
Closing the wrapper closes the source, which closes the upstream HTTP call.

### Route and writer

- The route reads events before it responds. Usage events at the start are held. The first
  text or tool-call event sets time to first token. If the backend fails before any content,
  the client gets a normal JSON error with its own status, and nothing is streamed.
- The writer (`api/openai/streaming.py`, `chat_completion_sse`) replays the held events, then
  reads the rest. It sends a role chunk first, then content and tool-call chunks. On a finish it
  sends a finish chunk, then a usage chunk when `stream_options.include_usage` is set and a usage
  event was seen, then `data: [DONE]`.
- On an `ErrorEvent` it sends one error object in the OpenAI envelope and no `[DONE]`. The
  ledger row records status 502. The HTTP status is already 200, because the headers went out
  with the first content.
- Before each chunk the writer checks `request.is_disconnected()`. A disconnect ends the stream
  with status 499. Starlette also cancels the body when the client leaves, and that takes the
  same path.
- `CancellingStreamingResponse` gives each send `SEND_STALL_SECONDS` (10 s). A send that stays
  blocked that long ends the response as a stalled client, with status 499 and a warning log
  that names `chatcmpl-<request id>`. Once sending starts, the body is closed on every exit,
  which closes upstream. A client that leaves before the body starts is not handled (ADR 0006).
- The writer has no application buffer. Events wait in the server's transport buffer, and a
  send blocks on it.

### Ledger for streams

The stream writes its own ledger row once, when it ends. The row is written before the
closing lines are sent, because clients hang up after `[DONE]`. A stream that fails before its
first content has no row of its own: the route writes it, as for a non-streamed request.

| How the stream ended | Status | `partial` |
|---|---|---|
| Finished normally, with `[DONE]` | 200 | false |
| Upstream error event, or stream cut without a finish | 502 | true |
| Client disconnected or stalled | 499 | true |
| Unexpected exception inside the gateway | 500 | true |

The row carries the usage the upstream reported before the cut. Nothing is estimated.
If the ledger write itself fails during a stream, the error is logged with its traceback and
the stream still completes. Non-streamed requests still fail when their ledger write fails.
A stream that fails before its first content is the exception to the stream rule: its row
is written by the route, so a failed write there replaces the upstream error with the
ledger error.

The full policy and its reasons are in ADR 0005 and ADR 0006.

## Request ledger

One `LedgerRow` per chat request, stored in Postgres (`storage/postgres.py`,
schema in `storage/migrations/0001_ledger.sql`). `python -m agentgate` uses the
Postgres ledger. `create_app` defaults to the in-memory ledger, which is what the
tests use. Requests that fail auth or body validation do not reach the route and
write no row. Non-streamed requests write their row in a `finally` block, so
failures are recorded too. Streamed requests write theirs at the end of the
stream, as described above. A stream that fails before its first content is written by the
route, like a non-streamed request. Cost is empty until pricing exists. Time to first
token is set for streamed replies that send content. `fallback_used` is always
false, because there is no fallback yet.

## Decisions

- ADR 0002: httpx for upstream model calls.
- ADR 0003: OpenAI chat completions as the primary ingress.
- ADR 0004: a static gateway API key, to be replaced by per-key auth in Week 7.
- ADR 0005: streams are normalized to core events, then written as OpenAI SSE.
- ADR 0006: mid-stream failure, client disconnect, slow client, and partial usage policy.

Updated each week; the final version lands in Week 12.

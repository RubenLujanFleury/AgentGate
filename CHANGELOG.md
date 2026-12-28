# Changelog

One line per week: what shipped, and what slipped.

## Streaming and the OpenAI-compatible backend

- Shipped: backend selection by `BACKEND` (`anthropic` or `openai_compat`, #21). The `openai_compat` adapter for any endpoint that speaks `POST {base_url}/chat/completions` (#14, streaming in #25). Stream events in `core/stream.py`, which every backend yields ([ADR 0005](docs/adr/0005-stream-normalization.md), #22). `stream: true` on `POST /v1/chat/completions` writes OpenAI SSE chunks, with `stream_options.include_usage` and tool-call deltas (#23). Tool calls on non-streamed chat completions (#13): `tools` and tool results go in, and `tool_calls` come back on the message. The failure, cancel, and partial policy ([ADR 0006](docs/adr/0006-stream-failure-cancel-and-partial-policy.md), #26): an error before the first content is a JSON error; a mid-stream failure ends with an error object and no `[DONE]`, recorded as 502; a client that leaves, or a send that stalls for 10 s, is recorded as 499; the ledger's `partial` and time-to-first-token fields are filled in.
- Open: the streaming compatibility tests (the OpenAI SDK, a contract suite run against the fake, Anthropic, and `openai_compat`, and a LangGraph agent) are in PR #28, which is not merged yet. They are not counted as shipped here.
- Slipped: retries and fallback (the resilience layer). Nothing retries, and `fallback_used` is always false. A failed ledger write during a stream is logged and the stream continues; a failed write on a non-streamed request still fails that request. The 10-second slow-client limit is not tuned against real clients and is not configurable. A client that leaves after the response is returned but before the body starts is not handled, and no test covers it (ADR 0006). The Anthropic-format edge (`POST /v1/messages`) is not built. Ledger cost stays empty until pricing exists. Tool choice other than `auto` is rejected.

## Week 2 · 16–22 Nov · Vertical slice (code complete; deployment open)

- Shipped: `POST /v1/chat/completions` and `GET /v1/models` in OpenAI format, with the OpenAI error envelope and an `x-request-id` on every response. Static gateway key auth (ADR 0004). A Postgres request ledger that writes one row per chat request (migration `0001`). Compatibility tests with the real OpenAI SDK, and import-linter contracts for `core`, `backends`, and `storage`. Verified live: the OpenAI SDK got a Claude reply through the gateway, and the ledger recorded it.
- Slipped: VM provisioning, DNS, and TLS (moved out of Week 2; the target may change to Kubernetes, not yet decided). The Anthropic spend cap is still to be set by hand. Streaming and tool calls return 400 until Week 3. Ledger cost and time to first token are empty until pricing and streaming exist.

## Week 1 · 9–15 Nov · Skeleton, VM, and TLS (in progress)

- Shipped: repo layout, FastAPI app stub (`/health`, `/version`), Dockerfile and compose, CI workflow, import-linter rules, Caddy config, ADR 0001.
- Slipped: VM provisioning, DNS, and TLS are not verified yet. Still open at the end of Week 2.

# Changelog

One line per week: what shipped, and what slipped.

## Week 2 · 16–22 Nov · Vertical slice (code complete; deployment open)

- Shipped: `POST /v1/chat/completions` and `GET /v1/models` in OpenAI format, with the OpenAI error envelope and an `x-request-id` on every response. Static gateway key auth (ADR 0004). A Postgres request ledger that writes one row per chat request (migration `0001`). Compatibility tests with the real OpenAI SDK, and import-linter contracts for `core`, `backends`, and `storage`. Verified live: the OpenAI SDK got a Claude reply through the gateway, and the ledger recorded it.
- Slipped: VM provisioning, DNS, and TLS (moved out of Week 2; the target may change to Kubernetes, not yet decided). The Anthropic spend cap is still to be set by hand. Streaming and tool calls return 400 until Week 3. Ledger cost and time to first token are empty until pricing and streaming exist.

## Week 1 · 9–15 Nov · Skeleton, VM, and TLS (in progress)

- Shipped: repo layout, FastAPI app stub (`/health`, `/version`), Dockerfile and compose, CI workflow, import-linter rules, Caddy config, ADR 0001.
- Slipped: VM provisioning, DNS, and TLS are not verified yet. Still open at the end of Week 2.

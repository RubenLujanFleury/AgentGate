# 0002. httpx for upstream model calls

Status: Accepted (Week 2)

## Context

Backend adapters call hosted model APIs over HTTP. The adapter needs an async
client, an injectable transport so unit tests never touch the network, and
typed exceptions for transport failures.

## Decision

Use `httpx` for backend calls. The Anthropic adapter takes an `httpx.AsyncClient`
in its constructor and tests it with `httpx.MockTransport`.

## Consequences

- `httpx` is a runtime dependency, not a dev-only one, because the adapter ships in the app.
- FastAPI's `TestClient` currently warns that it prefers `httpx2`. That is a warning only; revisit this ADR if it becomes a failure.
- Swapping the client library later only touches `backends/`, since nothing above the adapter sees an HTTP type.

## Alternatives considered

- `httpx2` (2.16.0): the newer package that Starlette's test client now names as its preferred client. Not chosen because the plan names `httpx`, and this project has no reason yet to depend on the newer package for production calls.
- `urllib` from the standard library: no async support, and no mock transport for tests.

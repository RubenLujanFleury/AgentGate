# 0010. Trace content capture, retention, and shared session state

Status: Accepted

## Context

The gateway will record spans for each request and for each tool call an agent makes. Three questions follow.

First, the spans can hold prompts, completions, and tool arguments and outputs. Those can contain personal or secret data, so capturing them has to be a choice. The owner also wants to read tool outputs when debugging, so the choice has to be easy to make.

Second, traces and metrics grow without limit unless something removes them.

Third, pairing a tool call with its result needs state that lives between requests. The state is held in memory today. One gateway instance then works, but a second instance cannot see the first one's pending calls, and a restart drops them.

## Decision

**Content capture is a setting, and it is off by default.** `CONTENT_CAPTURE` takes `true` or `false`, and it is `false` when unset.
- When `false`, spans and logs hold only structure: names, IDs, counts, sizes, durations, token counts, finish reasons, and outcomes. No prompt, completion, tool argument, or tool output text is written anywhere.
- When `true`, the gateway also writes prompt and completion text, tool arguments, and tool outputs as span attributes.
- Reason: the default must not leak what an agent is told or what a tool returns. The setting is read at startup, so a change needs a restart and cannot be flipped per request.
- The session key is a keyed hash (HMAC) of the first user message, computed with a server secret, and it is always recorded. A plain hash would let anyone with the trace store test a guess at a short prompt. The key secret is read from `TRACE_HASH_KEY` and is never logged.

**Retention is a setting, and it defaults to 7 days.** `TRACE_RETENTION` sets how long traces are kept, and `METRICS_RETENTION` sets how long Prometheus keeps metrics. Both default to `168h`.
- Reason: a week is enough to debug recent runs and short enough that captured content does not pile up. The owner can change either value without a code change.
- The ledger in Postgres is not covered by this setting. Its retention is a separate decision and is not changed here.

**Session state is held in Redis when more than one gateway instance runs.** `SESSION_STORE` takes `memory` or `redis`, and it is `memory` when unset. With `redis`, `REDIS_URL` gives the server. Pending tool calls are stored under the session key and the `tool_call_id`, with a time to live set by `PENDING_CALL_TTL` (default `1h`).
- Reason for Redis: it expires keys natively, so there is no sweeper to write. Each lookup is a single fast read, which suits a check on every request. Any instance can read the state, so a second instance can take over.
- Persistence: the Redis service in Compose runs with append-only persistence (`appendonly yes`, `appendfsync everysec`) on a named volume. A crash or a restart then keeps pending calls, and a replacement gateway instance can pick them up.
- Reason for not relying on the ledger: the ledger is the record of billed requests, and it stays in Postgres. Redis holds only the pending pairs needed to build spans. Losing them loses the tool-span detail for calls in flight at the time, and nothing billed.

## Consequences

- `CONTENT_CAPTURE`, `TRACE_RETENTION`, `METRICS_RETENTION`, `TRACE_HASH_KEY`, `SESSION_STORE`, `REDIS_URL`, and `PENDING_CALL_TTL` are new settings. They are documented in `docs/observability.md`.
- Redis becomes a second service in `compose.yaml`, with its own volume. This is a new runtime dependency, and the PR that adds it names it under "Dependency change".
- A Redis client library becomes a dependency of the gateway. It is installed only when `SESSION_STORE=redis` is used, but the package is still in the image.
- Turning content capture on writes prompt and tool text to the trace store. The owner must treat that store as sensitive. The default keeps it empty of that content.
- Trace retention is enforced by the trace store and the metrics store, not by the gateway. The exact setting name in each store is checked when the stack is built.

## Alternatives considered

- **Log-shipper sidecar that reads gateway logs.** Rejected: logs have no span structure, so parent-child links and durations would have to be rebuilt from text.
- **Postgres for session state.** Kept as the fallback. It works, but expiry needs a scheduled job, and every request would write to the main database.
- **In-memory session state only.** Rejected once more than one instance is needed. It is kept as the default for a single instance.
- **Content capture on by default.** Rejected: it would store prompts and tool output for every user without a choice.

## When to revisit

- A second gateway instance is actually run, or a multi-host setup is planned. Then confirm `SESSION_STORE=redis` in the deployment.
- Retention needs to differ by key or by model. Then the retention setting becomes a per-key policy in a new ADR.
- The content store is shared with people other than the owner. Then review what capture is allowed.

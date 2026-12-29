# 0010. Trace content capture, retention, and shared session state

Status: Accepted

## Context

The gateway will record spans for each request and for each tool call an agent makes. Four questions follow.

First, the spans can hold prompts, completions, and tool arguments and outputs. Those can contain personal or secret data, so capturing them has to be a choice. The owner also wants to read tool outputs when debugging, so the choice has to be easy to make.

Second, traces and metrics grow without limit unless something removes them.

Third, pairing a tool call with its result needs state that lives between requests. No tool-pairing or conversation state is built yet. Once it is, one gateway instance works, but a second instance cannot see the first one's pending calls, and a restart drops them.

Fourth, each conversation needs its own identity, so its requests can be grouped without merging different conversations. The gateway sees only the requests, not the client's conversation ID, and the client is not changed.

## Decision

**Content capture is a setting, and it is off by default.** `CONTENT_CAPTURE` takes `true` or `false`, and it is `false` when unset.
- When `false`, spans and logs hold only structure: names, IDs, counts, sizes, durations, token counts, finish reasons, and outcomes. No prompt, completion, tool argument, or tool output text is written anywhere.
- When `true`, the gateway also writes prompt and completion text, tool arguments, and tool outputs as span attributes.
- Reason: the default must not leak what an agent is told or what a tool returns. The setting is read at startup, so a change needs a restart and cannot be flipped per request.
- Conversation identity is derived from the messages, not from the API key. Each reply is fingerprinted: a keyed hash (HMAC, key `TRACE_HASH_KEY`) of the full message list plus the assistant's reply. The next request from the same conversation contains that same history, so its fingerprint finds the stored conversation ID and reuses it. A request with no match starts a new conversation with a new ID. The fingerprint is stored, never the text, and the key is never logged.
- Lookup: the lookup key is the fingerprint of the request's messages up to and including its last assistant message. The new user message is not part of it.
- Each request is still its own trace. Requests from one conversation share a `conversation.id` attribute, so a conversation is a set of traces, not one merged trace.
- Limit: two conversations with identical histories share an ID for as long as the fingerprint lives (`CONVERSATION_IDLE_TTL`, default 24 hours). Accepted, because identical histories are the same state. Revisit if identical histories are common in real traffic.

**Retention is a setting, and it defaults to 7 days.** `TRACE_RETENTION` sets how long traces are kept, and `METRICS_RETENTION` sets how long Prometheus keeps metrics. Both default to `168h`.
- Reason: a week is enough to debug recent runs and short enough that captured content does not pile up. The owner can change either value without a code change.
- The ledger in Postgres is not covered by this setting. Its retention is a separate decision and is not changed here.

**Session state is held in Redis when more than one gateway instance runs.** `SESSION_STORE` takes `memory` or `redis`, and it is `memory` when unset. With `redis`, `REDIS_URL` gives the server. Pending tool calls are stored under the conversation ID and the `tool_call_id`, with a time to live set by `PENDING_CALL_TTL` (default `1h`).
- Expiry: Redis drops expired keys on its own, but the gateway must still record a `no_result` span for each one. Each pending call is also added to a Redis sorted set scored by its deadline. A tool result that arrives before its deadline removes the call's entry from the set, so the sweep does not touch it. A sweep in the gateway closes calls whose deadline has passed. Its key lives for `PENDING_CALL_TTL` plus a grace period, so the sweep can still read a call after its deadline. The sweep removes each entry with `ZREM` and closes the call only if that removal succeeds, so two gateway replicas never close the same call. A call lost with Redis produces no span.
- Reason for Redis: each lookup is a single fast read, which suits a check on every request. Any instance can read the state, so a second instance can take over.
- Redis is part of the `observability` Compose profile. If Redis is down, requests still succeed and their tool spans are not recorded.
- Persistence: the Redis service in Compose runs with append-only persistence (`appendonly yes`, `appendfsync everysec`) on a named volume. A crash or a restart then keeps pending calls, and a replacement gateway instance can pick them up.
- Reason for not relying on the ledger: the ledger is the record of billed requests, and it stays in Postgres. Redis holds only the pending pairs needed to build spans. Losing them loses the tool-span detail for calls in flight at the time, and nothing billed.

## Consequences

- `CONTENT_CAPTURE`, `TRACE_RETENTION`, `METRICS_RETENTION`, `TRACE_HASH_KEY`, `SESSION_STORE`, `REDIS_URL`, and `PENDING_CALL_TTL` are new settings. They are documented in `docs/observability.md`.
- Redis becomes a second service in `compose.yaml`, under the `observability` profile, with its own volume.
- `CONVERSATION_IDLE_TTL` (default `24h`) sets how long a conversation fingerprint is kept after its last request.
- A Redis client library becomes a runtime dependency of the gateway. The PR that adds it names it under "Dependency change". The package is installed in the image, and used only when `SESSION_STORE=redis`.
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

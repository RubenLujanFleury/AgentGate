# Observability

Status: the design is accepted (ADRs 0010 and 0011). The settings below are not all built yet. Each one says when it lands.

The gateway can record traces and metrics for every request, and for each tool call an agent makes. You can turn this off, and you control what text is recorded and how long it is kept.

## What is recorded

With observability on, the gateway records:

- A span for each request, with the request ID, the model, the key used, and the outcome.
- Spans for the auth check, the backend call, and the stream lifetime.
- Token counts, finish reasons, and time to first token.
- One span per tool call, with the time between the model's `tool_calls` reply and the tool's result arriving. This includes the tool's own run time and the client's overhead, because the gateway cannot separate them. The attribute is `tool.round_trip_ms`.
- The agent run: calls that share a session key appear as one run. The session key is a keyed hash of the first user message, so the message text is never stored.

Tool names are always recorded. Arguments and outputs are recorded only if content capture is on.

## Settings

| Setting | Values | Default | What it does |
|---|---|---|---|
| `OBSERVABILITY` | `on`, `off` | `on` | `off` turns off all tracing and metrics. The gateway sends nothing to the Collector and keeps no tool pairing state. Not built yet. |
| `CONTENT_CAPTURE` | `true`, `false` | `false` | When `true`, prompts, completions, tool arguments, and tool outputs are written to spans. When `false`, only structure is written. Read at startup, so a change needs a restart. Not built yet. |
| `TRACE_RETENTION` | a duration, such as `168h` | `168h` (7 days) | How long Tempo keeps traces in the object store. Set in Tempo's configuration, with the key depending on the pinned Tempo version. Not built yet. |
| `METRICS_RETENTION` | a duration, such as `168h` | `168h` (7 days) | How long Prometheus keeps metrics. Set as Prometheus's retention flag. Not built yet. |
| `TRACE_HASH_KEY` | any secret string | required when observability is on | The key for the session hash. Keep it secret, and do not change it, or the same run gets a new key. Not built yet. |
| `SESSION_STORE` | `memory`, `redis` | `memory` | Where pending tool calls are kept. `memory` works for one gateway. `redis` lets several gateway instances share them and keeps them across a restart. Not built yet. |
| `REDIS_URL` | a Redis URL | unset | The Redis server, when `SESSION_STORE=redis`. Not built yet. |
| `PENDING_CALL_TTL` | a duration, such as `1h` | `1h` | How long a tool call waits for its result before it is closed as `no_result`. Not built yet. |

## Content capture

Content capture is **off by default**. With it off, the trace store holds no prompt, completion, tool argument, or tool output text.

Turn it on only if you need to read tool outputs or prompts while debugging. With it on:

- Prompts and tool text are written to the trace store, which lives on the VM's disk until `TRACE_RETENTION` removes it.
- Anyone who can open Grafana can read that text. Keep Grafana off the public internet.

To turn it on, set `CONTENT_CAPTURE=true` in `.env` and restart the gateway.

## Turning observability off

Set `OBSERVABILITY=off` and start the gateway without the `observability` Compose profile:

```
docker compose up -d
```

This runs the gateway and Postgres only. The Collector, Prometheus, Grafana, Tempo, and the object store do not start, and the gateway uses less memory. Requests still succeed.

With `OBSERVABILITY=on`, start the stack with the profile:

```
docker compose --profile observability up -d
```

If the Collector is down while observability is on, the gateway drops telemetry after a short timeout and keeps serving requests. A request never fails because telemetry is unavailable.

## Viewing traces

Open Grafana and choose Tempo in Explore. Grafana is not public. Each trace is one request. Calls that share a session key are one agent run. Open a tool span to see its name, its round-trip time, and, if content capture is on, its arguments and output.

Prometheus and Grafana are reached the same way. Grafana includes a panel of per-key usage, read from the ledger.

## Session state and restarts

With `SESSION_STORE=redis`, Redis keeps pending tool calls across a restart of the gateway. Redis writes its data to disk every second. If the gateway restarts, a tool call still waiting for its result is picked up again. If Redis itself is lost, pending calls are lost: their tool spans are closed as `no_result`, and nothing billed is lost, because billing is recorded in Postgres.

## Versions

- Grafana Tempo, pinned in `compose.yaml`. Traces are stored in an S3-compatible object store, which every gateway replica can share (see ADR 0011).
- RustFS is the object store. It is a young, Apache-2.0 S3-compatible server, chosen for testing. MinIO's community image is no longer published, so it was not used.

## Related decisions

- [ADR 0010](adr/0010-trace-content-retention-and-session-state.md): content capture, retention, and shared session state.
- [ADR 0011](adr/0011-observability-stack.md): the observability stack and the off switch.

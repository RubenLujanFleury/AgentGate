# Observability

Status: the design is accepted (ADRs 0010 and 0011). The settings below are not all built yet. The "Status" column says which ones are not built.

The gateway can record traces and metrics for every request, and for each tool call an agent makes. You can turn this off, and you control what text is recorded and how long it is kept.

## What is recorded

With observability on, the gateway records:

- A span for each request, with the request ID, the model, the key used, the conversation ID, and the outcome.
- Spans for the auth check, the backend call, and the stream lifetime.
- Token counts, finish reasons, and time to first token.
- One span per tool call, with the time between the model's `tool_calls` reply and the tool's result arriving. This includes the tool's own run time and the client's overhead, because the gateway cannot separate them. The attribute is `tool.round_trip_ms`.

Each request is its own trace. A request with a valid W3C `traceparent` header joins the caller's trace, and its request span is a child of the caller's span. A missing or malformed header starts a new trace. Requests from one conversation share a `conversation.id` attribute, so a conversation is a set of traces you can filter together. Traces are never merged across conversations.

Tool names are always recorded. Arguments and outputs are recorded only if content capture is on.

## How a conversation is identified

The gateway cannot see the client's conversation ID, and the client is not changed. Instead, each reply is fingerprinted from the full message list plus the assistant's reply, using a keyed hash (`TRACE_HASH_KEY`). The next request from the same conversation carries that same history, so it finds the same fingerprint and reuses the conversation ID. A request that matches nothing starts a new conversation.

Only the fingerprint is stored, never the message text. Each reply's fingerprint is kept as its own entry, for up to `CONVERSATION_IDLE_TTL` (default 24 hours), and each entry is used by one request only. Two runs with identical histories each keep their own ID, so they are never merged. But their histories cannot be told apart, so after they fork, their next turns may take each other's ID. Their traces can then group under the wrong run. This is accepted, because identical histories are the same state.

## Settings

| Setting | Values | Default | What it does | Status |
|---|---|---|---|---|
| `OBSERVABILITY` | `on`, `off` | `on` | `off` turns off tracing and metrics. The gateway exports nothing and keeps no tool-pairing state. `on` exports to the Collector when `OTEL_EXPORTER_OTLP_ENDPOINT` is set. | `off` is built. `on` with an endpoint exports spans and metrics (issue #52). Without an endpoint it records nothing and logs a warning. |
| `CONTENT_CAPTURE` | `true`, `false` | `false` | When `true`, prompts, completions, tool arguments, and tool outputs are written to spans. When `false`, only structure is written. Read at startup, so a change needs a restart. | Not built yet |
| `TRACE_RETENTION` | a duration, such as `168h` | `168h` (7 days) | How long Tempo keeps traces in the object store. Set in Tempo's configuration; the key depends on the pinned Tempo version. | Not built yet |
| `METRICS_RETENTION` | a duration, such as `168h` | `168h` (7 days) | How long Prometheus keeps metrics. Set as Prometheus's retention flag. | Not built yet |
| `TRACE_HASH_KEY` | any secret string | required when observability is on | The key for the conversation fingerprints. Keep it secret. Changing it starts new conversation IDs. A missing key with observability on stops the gateway at startup. | Built (issue #57). The key is checked at startup and keys the fingerprints. |
| `SESSION_STORE` | `memory`, `redis` | `memory` | Where conversation fingerprints are kept. `memory` works for one gateway. `redis` lets several gateway instances share them and keeps them across a restart. | Built for conversation fingerprints. Pending tool calls are not stored in Redis yet. |
| `REDIS_URL` | a Redis URL | unset | The Redis server, when `SESSION_STORE=redis`. | Built for conversation fingerprints. |
| `PENDING_CALL_TTL` | a duration, such as `1h` | `1h` | How long a tool call waits for its result before it is closed as `no_result`. | Not built yet |
| `CONVERSATION_IDLE_TTL` | a duration, such as `24h` | `24h` | How long a conversation's fingerprint is kept after its last request. | Built (issue #57) |

## Turning observability off

Set `OBSERVABILITY=off` in `.env`, then run `docker compose up -d`. Compose reads `.env` only when it creates a container, so `docker compose restart` does not pick up the change. With `off`, the gateway wires the no-op recorder, starts no exporter, and keeps no tool-pairing or conversation state. Requests still succeed, and no spans or metrics leave the process.

With `OBSERVABILITY=on` (the default) and `OTEL_EXPORTER_OTLP_ENDPOINT` unset, the gateway logs a warning at startup and records nothing. With the endpoint set, spans and metrics go to the Collector over OTLP/HTTP. A failed export is logged and does not fail the request. Any other value stops the gateway at startup and names the bad value.

Use `off` for local projects that do not run the observability profile. You do not need the Collector, Grafana, or Redis for the gateway to run.

## Content capture

Content capture is **off by default**. With it off, the trace store holds no prompt, completion, tool argument, or tool output text.

Turn it on only if you need to read tool outputs or prompts while debugging. With it on:

- Prompts and tool text are written to the trace store, which is RustFS-backed Tempo storage until `TRACE_RETENTION` removes it.
- Anyone who can open Grafana can read that text. Keep Grafana off the public internet.

To turn it on, set `CONTENT_CAPTURE=true` in `.env` and restart the gateway with `docker compose up -d` (a plain `docker compose restart` does not reload `.env`).

## Setting up

1. Set `TRACE_HASH_KEY` in `.env` to a long random string. Observability is on by default, and the gateway will not start without this key.
2. Start the gateway alone, without observability. Set `OBSERVABILITY=off` in `.env` first:

   ```
   docker compose up -d
   ```

   This runs the gateway and Postgres only. Tool spans are not recorded. Requests still succeed.

3. Start the gateway with observability. In `.env`, set `OBSERVABILITY=on`, `SESSION_STORE=redis`, and `REDIS_URL` to the Redis service (`redis://redis:6379`). Set `OTEL_EXPORTER_OTLP_ENDPOINT=http://otel-collector:4318` too. Then start the stack with `make observability-up` (monolithic Tempo), or `TEMPO_MODE=distributed make observability-up` for distributed Tempo. See [Trace store](#trace-store-tempo-and-rustfs).

   Each command adds the Collector, Prometheus, Grafana, Tempo, the object store, and Redis. Without make, pass `--profile observability --profile tempo-monolithic` (or `tempo-distributed`) to `docker compose up -d`.

   Without `OTEL_EXPORTER_OTLP_ENDPOINT`, the gateway logs a warning at startup and records nothing, so the dashboards stay empty.

If the Collector is down while observability is on, telemetry is dropped after a short timeout and requests keep working. A request never fails because telemetry is unavailable.

## Viewing traces

Once a tracer and meter provider are built with the AgentGate resource, the service name in traces and metrics is `agentgate` by default. Set `OTEL_SERVICE_NAME` to override it, or set `service.name` in `OTEL_RESOURCE_ATTRIBUTES`; `OTEL_SERVICE_NAME` wins over `OTEL_RESOURCE_ATTRIBUTES`.

Open Grafana and choose Tempo in Explore. Grafana is not public. Each trace is one request. Filter by `conversation.id` to see one conversation. Open a tool span to see its name, its round-trip time, and, if content capture is on, its arguments and output.

Grafana also has a panel of per-key usage, read from the ledger.

## Redis, restarts, and outages

Redis is part of the `observability` profile. Conversation fingerprints live there when `SESSION_STORE=redis`. Tool-pairing state is still in memory.

- **Restart of the gateway:** Redis keeps pending calls, so a call still waiting for its result is picked up again.
- **Redis writes:** Redis saves its data to disk every second, so a Redis restart keeps almost everything.
- **Redis lost, or not running:** requests still succeed, and tool spans for calls in that window are not recorded. Billing is not affected, because billing is recorded in Postgres.
- **Expiry:** a pending call that passes `PENDING_CALL_TTL` is closed as `no_result` by a sweep in the gateway.

## Trace store: Tempo and RustFS

Traces are stored by Grafana Tempo in RustFS, an S3-compatible object store. Both are in the `observability` profile. Tempo runs in one of two modes, chosen by `TEMPO_MODE` (set in `.env` or the shell):

- `monolithic` (default): one Tempo process. No Kafka.
- `distributed`: one Tempo process per component, with Kafka as the write queue. Use it when one Tempo process is the bottleneck.

Both modes read and write the same `tempo` bucket in RustFS, so blocks written in one mode stay readable in the other. Tempo's retention (`TRACE_RETENTION`, default `168h`) is set in both modes. In distributed mode the backend scheduler and worker apply it, and the worker must reach the scheduler for it to run. The delete itself is not tested yet (issue #54).

One command per mode. Each starts the `observability` profile with that mode's Tempo:

```
make observability-up                          # monolithic (default)
TEMPO_MODE=distributed make observability-up   # distributed, adds Kafka
```

The same commands without make:

```
docker compose --profile observability --profile tempo-monolithic up -d
docker compose --profile observability --profile tempo-distributed up -d
```

Tempo's OTLP receiver is on `127.0.0.1:4318` and its query API on `127.0.0.1:3200` on the host, in both modes. RustFS is not published to the host.

Consumers on the Compose network (Grafana's Tempo datasource and the Collector's trace exporter) use different service names in each mode. `make observability-up` sets them for you:

| Mode | Query address (`TEMPO_QUERY_URL`, for Grafana) | OTLP address (`TEMPO_OTLP_ENDPOINT`, for the Collector) |
|---|---|---|
| `monolithic` (default) | `http://tempo:3200` | `tempo:4318` |
| `distributed` | `http://query-frontend:3200` | `distributor:4318` |

Without make, set both variables to the values for your mode in the same command as `docker compose`.

### Switching modes

Stop the stack first, then start it in the other mode. Switching drops traces that are still in memory or in Kafka. Traces already written to RustFS are kept. Switch when no traffic is running.

```
docker compose stop tempo distributor live-store block-builder backend-scheduler backend-worker querier query-frontend kafka
TEMPO_MODE=distributed make observability-up
```

### Versions and checks

| Image | Pinned version | Used by |
|---|---|---|
| `grafana/tempo` | `3.1.2` | both modes |
| `rustfs/rustfs` | `1.1.0` | both modes |
| `amazon/aws-cli` | `2.44.10` | creates the `tempo` bucket once (`rustfs-init`) |
| `apache/kafka` | `4.4.0` | distributed only |

The Tempo configurations are `deploy/tempo/monolithic.yaml` and `deploy/tempo/distributed.yaml`. They follow Tempo 3.1.2's example configs. Compose passes the RustFS keys and `TRACE_RETENTION` into each Tempo container, with defaults (`agentgate-rustfs` and `168h`), so nothing is required. To change them, set them in `.env`. Tempo's `-config.expand-env` reads only plain `${NAME}`, so the configs have no defaults of their own.

RustFS credentials default to test values. Set `RUSTFS_ACCESS_KEY` and `RUSTFS_SECRET_KEY` in `.env` to replace them.

### Known limits

- Switching modes drops traces still in memory or in Kafka. Switch when no traffic is running (see above).
- The Collector (issue #52) is not on `main` yet. Until it is, the gateway does not send spans to Tempo, so the path is tested with a direct OTLP write to Tempo.
- The distributed config runs one instance of each component. It is a test topology, not a sized one.

## Versions

- Grafana Tempo, pinned in `compose.yaml`. Traces are stored in an S3-compatible object store, which every gateway replica can share (see ADR 0011).
- RustFS is the object store. It is a young, Apache-2.0 S3-compatible server, chosen for testing. MinIO's community image is no longer published, so it was not used.

## Related decisions

- [ADR 0010](adr/0010-trace-content-retention-and-session-state.md): content capture, retention, conversation identity, and shared session state.
- [ADR 0011](adr/0011-observability-stack.md): the observability stack and the off switch.

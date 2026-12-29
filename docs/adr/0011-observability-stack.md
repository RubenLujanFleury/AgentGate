# 0011. Observability stack and an off switch

Status: Accepted

## Context

The gateway will record traces and metrics (ADR 0010 covers what the traces hold and how long they are kept). The owner also wants the gateway to run without this stack when no agent needs it, so it stays small.

The choices are the instrumentation library, the component between the gateway and the stores, the trace store and its UI, the metrics store, the dashboard tool, and how the whole stack is switched off.

The gateway runs on one VM under Docker Compose (ADR 0001), and the trace data may hold sensitive text when content capture is on (ADR 0010). That rules out a hosted service as the default, because the data would leave the VM.

Jaeger is the trace UI. Its v1 line reached end-of-life on 31 December 2025, and v2 is built on the OpenTelemetry Collector, so this ADR uses v2. The version used is pinned in `compose.yaml`, and the current release is 2.23.0 at the time of writing.

## Decision

**Instrumentation: the OpenTelemetry SDK, called from the gateway process.** Spans and metrics go through the recorder interface, so unit tests use a no-op recorder and the SDK is only one implementation.
- Reason: OpenTelemetry is the vendor-neutral standard, and it has GenAI semantic conventions for model calls. Anything that reads OTLP can receive the data later.

**Export: OTLP to an OpenTelemetry Collector.** The gateway sends to the Collector only. The Collector forwards traces to Jaeger and metrics to Prometheus.
- Reason: the Collector lets the store behind it change without a gateway change. It also batches and retries exports, so a slow store does not slow requests.

**Traces: Jaeger v2 all-in-one with Badger storage.** The Badger span TTL is set with `jaeger_storage.backends.<name>.badger.ttl.spans` and defaults to 72 hours; this ADR sets it from `TRACE_RETENTION` (default `168h`). The key was confirmed in Jaeger's v1 Badger config source, which v2 uses, at tag v2.4.0. It has not yet been run on this stack, and the stack build issue checks it.
- Reason: Jaeger shows a span tree with durations and attributes, which is what the owner asked to see. v2 takes OTLP natively and is maintained. Badger needs no separate database, and it only runs on one node, which matches one VM.
- Limit: Badger cannot scale horizontally. If the gateway ever runs on several hosts, the trace store must change to a shared backend (a new ADR).

**Metrics: Prometheus, with `METRICS_RETENTION` (default `168h`) as its retention flag.**
- Reason: Prometheus is the common store for these metrics and works with Grafana without extra setup.

**Dashboards: Grafana, provisioned from JSON files in the repo.** The per-key usage panel reads the Postgres ledger directly.
- Reason: the dashboards are reviewed as code. Grafana reads both Prometheus and Postgres, so no data has to be copied.

**Off switch: `OBSERVABILITY` (`on` or `off`, default `on`).**
- `off`: the gateway uses the no-op recorder and does not start an exporter. No spans, metrics, or tool pairing state are recorded or written to Redis.
- `on`: the gateway exports to the Collector. If the Collector is down, exports are dropped after a short timeout, and requests still succeed.
- The observability services (Collector, Prometheus, Grafana, Jaeger) sit in a Compose profile named `observability`. Starting the gateway without that profile runs the gateway and Postgres only.
- Reason: the owner can run a lighter gateway when no agent needs traces. The gateway must never fail a request because telemetry is unavailable.

## Consequences

- The Compose file gains four services under the `observability` profile. They use more memory on the VM than the gateway itself, so the VM size is checked before the profile is enabled by default.
- The Jaeger, Collector, Prometheus, and Grafana image versions are pinned in `compose.yaml`. An upgrade is a separate PR.
- `OBSERVABILITY=off` is a supported mode. Tests must cover it, and the docs say what it changes.
- Trace and metric retention are set by the stores, not by the gateway. ADR 0010 covers the values.

## Alternatives considered

- **Grafana Tempo for traces.** Reasonable and Grafana-native, and it can keep data in object storage. Rejected for now: the owner asked for Jaeger's span view, and Tempo would add a storage choice this project doesn't need yet. It stays a candidate if the stack moves to shared storage.
- **Zipkin.** Simpler, but less active development and a weaker attribute view than Jaeger.
- **A hosted observability service.** Rejected as the default: traces may contain prompts and tool output, which would leave the VM. It could be added later as an exporter.
- **No Collector, the gateway exports straight to each store.** Rejected: it ties the gateway to each store's protocol, and a slow store would block exports.

## When to revisit

- The gateway runs on more than one host (the trace store changes).
- The VM cannot hold the observability profile alongside the gateway.
- Jaeger drops the Badger store or changes the TTL key (the docs and this ADR change together).

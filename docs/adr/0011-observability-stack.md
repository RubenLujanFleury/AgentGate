# 0011. Observability stack and an off switch

Status: Accepted

## Context

The gateway will record traces and metrics (ADR 0010 covers what the traces hold and how long they are kept). The owner also wants the gateway to run without this stack when no agent needs it, so it stays small.

The choices are the instrumentation library, the component between the gateway and the stores, the trace store and its UI, the metrics store, the dashboard tool, and how the whole stack is switched off.

The target is a self-hosted kind (Kubernetes in Docker) cluster that runs more than one gateway replica. Docker Compose is used for local testing first, and both must run the same stack. The trace data may hold sensitive text when content capture is on (ADR 0010), so a hosted service is not the default: the data would leave our infrastructure.

The trace store is Grafana Tempo. Jaeger v2 was considered first. It was replaced because its Badger store is a local store read by one Jaeger process, so a Jaeger trace backend cannot be scaled out as a set of replicas. Tempo keeps its blocks in a shared object store, so its query and ingest components can run as several replicas.

This ADR supersedes ADR 0001 for the deployment target: a self-hosted kind cluster replaces the single VM. ADR 0001 stays in place as history.

## Decision

**Instrumentation: the OpenTelemetry SDK, called from the gateway process.** Spans and metrics go through the recorder interface, so unit tests use a no-op recorder and the SDK is only one implementation.
- Reason: OpenTelemetry is the vendor-neutral standard, and it has GenAI semantic conventions for model calls. Anything that reads OTLP can receive the data later.

**Export: OTLP to an OpenTelemetry Collector, for traces and metrics.** The gateway pushes both to the Collector. The Collector forwards traces to Tempo and metrics to Prometheus (through its Prometheus remote-write exporter).
- Reason: the Collector is the production-grade choice. It lets the store behind it change without a gateway change, it batches and retries exports, and a slow store does not slow requests. The gateway exposes no `/metrics` endpoint, so there is one exporter for both signals.

**Traces: Grafana Tempo with S3-compatible object storage.** Tempo writes trace blocks to an object store, so every gateway replica can share one trace store.
- Reason: Tempo is open source, runs in Docker Compose for local testing and in Kubernetes for the kind cluster, and Grafana reads it. The same backend is used in both places, so there is no second swap later.
- Retention: `TRACE_RETENTION` (default `168h`) is written into Tempo's configuration. The exact key depends on the Tempo version. Newer Tempo releases replace the compactor with a backend scheduler and worker, so the key is confirmed against the pinned version before it is built.
- Object store: RustFS, an Apache-2.0 S3-compatible server. MinIO was requested, but its community edition stopped publishing Docker images and binaries in late 2025. RustFS is a test choice for this project: it is young (1.0 is recent), so it can be replaced by another S3-compatible store without changing the gateway.

**Metrics: Prometheus, with `METRICS_RETENTION` (default `168h`) as its retention flag.**
- Reason: Prometheus is the common store for these metrics and works with Grafana without extra setup.

**Dashboards: Grafana, provisioned from JSON files in the repo.** The per-key usage panel reads the Postgres ledger directly.
- Reason: the dashboards are reviewed as code. Grafana reads both Prometheus and Postgres, so no data has to be copied.

**Off switch: `OBSERVABILITY` (`on` or `off`, default `on`).**
- `off`: the gateway uses the no-op recorder and does not start an exporter. No spans, metrics, or tool pairing state are recorded or written to Redis.
- `on`: the gateway exports to the Collector. If the Collector is down, exports are dropped after a short timeout, and requests still succeed.
- The observability services (Collector, Prometheus, Grafana, Tempo, the object store, and Redis) sit in a Compose profile named `observability`. Starting the gateway without that profile runs the gateway and Postgres only. With the profile off, tool spans are not recorded; requests still succeed.
- Reason: the owner can run a lighter gateway when no agent needs traces. The gateway must never fail a request because telemetry is unavailable.

## Consequences

- The Compose file gains five services under the `observability` profile: the Collector, Prometheus, Grafana, Tempo, and the object store. Redis is also in the profile (ADR 0010). Together they use more memory than the gateway, so the host size is checked before the profile is enabled by default.
- The Tempo, Collector, Prometheus, Grafana, and object-store image versions are pinned in `compose.yaml`. An upgrade is a separate PR.
- RustFS is young. Its 1.0 release is recent, and the project's speed and compatibility claims are not independently checked. Tempo must be tested against it (writes, reads, and retention deletes) before the version is pinned. The project is not production, so changing the store later is acceptable.
- `OBSERVABILITY=off` is a supported mode. Tests must cover it, and the docs say what it changes.
- Trace and metric retention are set by the stores, not by the gateway. ADR 0010 covers the values.

## Alternatives considered

- **Jaeger v2 with Badger.** Its span view is good, and it works for one trace backend. Rejected because Badger is a local store read by one Jaeger process, so the trace backend cannot be scaled out. Jaeger is still usable for a single-instance local run if needed.
- **Zipkin.** Simpler, but less active development and a weaker attribute view than Jaeger.
- **A hosted observability service.** Rejected as the default: traces may contain prompts and tool output, which would leave our infrastructure. It could be added later as an exporter.
- **No Collector, the gateway exports straight to each store.** Rejected: it ties the gateway to each store's protocol, and a slow store would block exports.

## When to revisit

- The Tempo deployment cannot meet a requirement, such as a store the kind cluster cannot run, so the trace store must change.
- The kind cluster cannot hold the observability services alongside the gateway.
- The chosen object store changes, or the pinned Tempo version changes its retention key (the docs and this ADR change together).

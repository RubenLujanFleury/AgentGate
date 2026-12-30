"""Specs for the observability stack files: compose services, Collector, Prometheus, Grafana (#52).

Reads the files only. No containers, no network.
Run: uv run pytest tests/unit/test_observability_stack.py -q
"""

import json
import re
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.backends.fake import FakeBackend
from agentgate.config import Settings
from agentgate.core.types import Message, Response, TextPart, Usage
from agentgate.observability import gateway_metrics

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
SERVICES = COMPOSE["services"]
STACK = ["otel-collector", "prometheus", "grafana", "redis"]
DASHBOARD = ROOT / "deploy/grafana/dashboards/gateway.json"


def test_each_stack_service_is_under_the_observability_profile_and_pinned() -> None:
    for name in STACK:
        service = SERVICES[name]
        assert service["profiles"] == ["observability"], name
        tag = service["image"].rsplit(":", 1)
        assert len(tag) == 2 and tag[1] not in ("", "latest"), f"{name} image is not pinned"


def test_the_app_and_db_services_are_not_in_the_profile() -> None:
    assert "profiles" not in SERVICES["app"]
    assert "profiles" not in SERVICES["db"]


def test_redis_persists_append_only_every_second_on_a_named_volume() -> None:
    redis = SERVICES["redis"]
    command = " ".join(str(part) for part in redis["command"])
    assert "--appendonly yes" in command
    assert "--appendfsync everysec" in command
    mounts = [volume for volume in redis["volumes"] if volume.endswith(":/data")]
    assert len(mounts) == 1
    named = mounts[0].split(":", 1)[0]
    assert named in COMPOSE["volumes"], "the redis data must be a named volume"


def test_prometheus_accepts_remote_write_and_keeps_metrics_for_the_retention_window() -> None:
    command = " ".join(str(part) for part in SERVICES["prometheus"]["command"])
    assert "--web.enable-remote-write-receiver" in command
    assert "--storage.tsdb.retention.time=168h" in command


def test_collector_receives_otlp_and_sends_metrics_by_remote_write() -> None:
    config = yaml.safe_load((ROOT / "deploy/otel-collector/config.yaml").read_text("utf-8"))
    assert "otlp" in config["receivers"]
    remote = config["exporters"]["prometheus_remote_write"]
    assert remote["endpoint"] == "http://prometheus:9090/api/v1/write"
    pipelines = config["service"]["pipelines"]
    assert pipelines["metrics"]["exporters"] == ["prometheus_remote_write"]
    assert pipelines["traces"]["exporters"] == ["otlp_http/tempo"]
    assert "otlp_http/tempo" in config["exporters"]
    # The Collector expands ${VAR} but not ${VAR:-default}; the default lives in compose.yaml.
    # The variable is host:port (no scheme), so the scheme is added here.
    endpoint = config["exporters"]["otlp_http/tempo"]["endpoint"]
    assert endpoint == "http://${TEMPO_OTLP_ENDPOINT}"


def test_collector_and_grafana_read_the_tempo_addresses_with_monolithic_defaults() -> None:
    collector_env = SERVICES["otel-collector"]["environment"]
    assert collector_env["TEMPO_OTLP_ENDPOINT"] == "${TEMPO_OTLP_ENDPOINT:-tempo:4318}"
    grafana_env = SERVICES["grafana"]["environment"]
    assert grafana_env["TEMPO_QUERY_URL"] == "${TEMPO_QUERY_URL:-http://tempo:3200}"


def test_collector_and_grafana_mount_their_config_from_the_repo() -> None:
    collector_volumes = " ".join(SERVICES["otel-collector"]["volumes"])
    assert "./deploy/otel-collector/config.yaml" in collector_volumes
    grafana_volumes = " ".join(SERVICES["grafana"]["volumes"])
    assert "./deploy/grafana/provisioning" in grafana_volumes
    assert "./deploy/grafana/dashboards" in grafana_volumes
    assert (ROOT / "deploy/prometheus/prometheus.yml").is_file()


def test_grafana_provisions_the_prometheus_datasource_and_the_dashboard_folder() -> None:
    datasource = yaml.safe_load(
        (ROOT / "deploy/grafana/provisioning/datasources/prometheus.yml").read_text("utf-8")
    )
    source = datasource["datasources"][0]
    assert source["type"] == "prometheus"
    assert source["url"] == "http://prometheus:9090"
    provider = yaml.safe_load(
        (ROOT / "deploy/grafana/provisioning/dashboards/agentgate.yml").read_text("utf-8")
    )
    assert provider["providers"][0]["options"]["path"] == "/var/lib/grafana/dashboards"


def test_grafana_provisions_a_tempo_datasource_on_the_compose_network() -> None:
    datasource = yaml.safe_load(
        (ROOT / "deploy/grafana/provisioning/datasources/tempo.yml").read_text("utf-8")
    )
    source = datasource["datasources"][0]
    assert source["name"] == "Tempo"
    assert source["uid"] == "tempo"
    assert source["type"] == "tempo"
    # Grafana expands ${VAR} but not ${VAR:-default}; the default lives in compose.yaml.
    assert source["url"] == "${TEMPO_QUERY_URL}"
    assert source["jsonData"]["tracesToMetrics"]["datasourceUid"] == "prometheus"


def _prometheus_name(otel_name: str) -> str:
    """How the Collector's remote-write exporter renames a gateway metric in Prometheus."""
    return otel_name.replace(".", "_")


def test_dashboard_is_valid_json_and_every_panel_queries_a_gateway_metric() -> None:
    dashboard = json.loads(DASHBOARD.read_text(encoding="utf-8"))
    known = {
        _prometheus_name(name)
        for name in (
            gateway_metrics.REQUESTS,
            gateway_metrics.ERRORS,
            gateway_metrics.TOKENS,
            gateway_metrics.COST,
            gateway_metrics.LATENCY,
            gateway_metrics.OVERHEAD,
            gateway_metrics.TIME_TO_FIRST_TOKEN,
        )
    }
    panels: list[dict[str, Any]] = dashboard["panels"]
    assert panels, "the dashboard has no panels"
    for panel in panels:
        exprs = [target["expr"] for target in panel["targets"]]
        assert exprs, f"panel {panel['title']!r} has no query"
        for expr in exprs:
            names = re.findall(r"[a-z_]+", expr)
            assert any(name.startswith(metric) for name in names for metric in known), (
                f"panel {panel['title']!r} queries no gateway metric: {expr}"
            )


def test_gateway_exposes_no_metrics_endpoint() -> None:
    settings = Settings(
        commit_hash="abc1234",
        database_url="postgresql://unused",
        gateway_api_key="gw",
        anthropic_api_key="k",
    )
    reply = Response(
        id="msg_1",
        model="m",
        created=0,
        message=Message(role="assistant", parts=[TextPart(text="hi")]),
        finish_reason="stop",
        usage=Usage(prompt_tokens=1, completion_tokens=1),
    )
    client = TestClient(create_app(settings, FakeBackend(script=[reply]), served_models=("m",)))
    assert client.get("/metrics").status_code == 404


DOCS = ROOT / "docs/observability.md"
ENV_EXAMPLE = ROOT / ".env.example"
COLLECTOR_ENDPOINT = "http://otel-collector:4318"


def test_the_setup_steps_set_the_collector_endpoint() -> None:
    text = DOCS.read_text(encoding="utf-8")
    setup = text.split("## Setting up", 1)[1].split("\n## ", 1)[0]
    assert f"OTEL_EXPORTER_OTLP_ENDPOINT={COLLECTOR_ENDPOINT}" in setup


def test_env_example_leaves_the_collector_endpoint_out_by_default() -> None:
    lines = ENV_EXAMPLE.read_text(encoding="utf-8").splitlines()
    active = [line for line in lines if line.startswith("OTEL_EXPORTER_OTLP_ENDPOINT=")]
    assert all(line.split("=", 1)[1].strip() == "" for line in active)
    commented = f"# OTEL_EXPORTER_OTLP_ENDPOINT={COLLECTOR_ENDPOINT}"
    assert commented in lines
    comment_block = lines[: lines.index(commented)]
    preceding = " ".join(comment_block[-3:])
    assert "observability profile" in preceding
    assert "set" in preceding.lower()
    assert "localhost" not in " ".join(lines)

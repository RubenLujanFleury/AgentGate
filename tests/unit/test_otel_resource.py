"""Specs for the OpenTelemetry resource's service.name (observability/otel.py).

No collector, no network. Run: uv run pytest tests/unit/test_otel_resource.py -q
"""

import pytest

from agentgate.observability.otel import build_resource


def test_default_service_name_is_agentgate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OTEL_SERVICE_NAME", raising=False)

    assert build_resource().attributes["service.name"] == "agentgate"


def test_otel_service_name_env_var_overrides_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_SERVICE_NAME", "other")

    assert build_resource().attributes["service.name"] == "other"

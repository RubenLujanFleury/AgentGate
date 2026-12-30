"""Specs for the Week 1 HTTP endpoints. These fail until create_app is implemented."""

from collections.abc import AsyncGenerator

from fastapi.testclient import TestClient

from agentgate.api.app import create_app
from agentgate.config import Settings
from agentgate.core.stream import StreamEvent
from agentgate.core.types import Request, Response
from agentgate.observability import NoopRecorder

SETTINGS = Settings(
    commit_hash="abc1234",
    database_url="postgresql://unused",
    anthropic_api_key="sk-ant-unused",
    gateway_api_key="gw-unused",
)


class _UnusedBackend:
    """Health and version never call the backend."""

    name = "fake"
    supports_tools = True

    async def complete(self, request: Request) -> Response:
        raise RuntimeError("the health and version tests should not reach the backend")

    def stream(self, request: Request) -> AsyncGenerator[StreamEvent, None]:
        raise NotImplementedError


def test_health_returns_200() -> None:
    client = TestClient(create_app(SETTINGS, _UnusedBackend()))

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_version_returns_commit_hash() -> None:
    client = TestClient(create_app(SETTINGS, _UnusedBackend()))

    response = client.get("/version")

    assert response.status_code == 200
    assert "abc1234" in response.text


def test_create_app_keeps_the_recorder_on_app_state() -> None:
    recorder = NoopRecorder()

    app = create_app(SETTINGS, _UnusedBackend(), recorder=recorder)

    assert app.state.recorder is recorder

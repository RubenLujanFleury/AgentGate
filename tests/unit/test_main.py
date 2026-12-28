"""Specs for main(): it builds the app from the environment and serves it."""

import logging
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

import agentgate.__main__ as entry
from agentgate.__main__ import main

BASE = {
    "DATABASE_URL": "postgresql://user:pass@localhost:5432/agentgate",
    "AGENTGATE_COMMIT_HASH": "abc1234",
    "GATEWAY_API_KEY": "gw-test",
}
ANTHROPIC = BASE | {"ANTHROPIC_API_KEY": "sk-ant-test"}
OPENAI_COMPAT = BASE | {
    "BACKEND": "openai_compat",
    "OPENAI_COMPAT_BASE_URL": "http://ollama:11434/v1",
    "OPENAI_COMPAT_API_KEY": "sk-compat-test",
    "SERVED_MODELS": "llama3.2",
}
FALLBACK = ANTHROPIC | {
    "FALLBACK_BACKEND": "openai_compat",
    "OPENAI_COMPAT_BASE_URL": "http://ollama:11434/v1",
    "FALLBACK_SERVED_MODELS": "llama3.2",
}
BACKEND_VARS = (
    "BACKEND",
    "SERVED_MODELS",
    "ANTHROPIC_API_KEY",
    "OPENAI_COMPAT_BASE_URL",
    "OPENAI_COMPAT_API_KEY",
    "FALLBACK_BACKEND",
    "FALLBACK_SERVED_MODELS",
)


def run_main(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> list[tuple[Any, dict[str, Any]]]:
    """Run main() with exactly these variables set, and return the uvicorn.run calls."""
    for name in BACKEND_VARS:
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[Any, dict[str, Any]]] = []

    def fake_run(app: Any, **kwargs: Any) -> None:
        calls.append((app, kwargs))

    monkeypatch.setattr(uvicorn, "run", fake_run)
    main()
    return calls


def test_main_serves_the_app_on_all_interfaces_port_8000(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = run_main(monkeypatch, ANTHROPIC)

    assert len(calls) == 1
    app, kwargs = calls[0]
    assert isinstance(app, FastAPI)
    assert kwargs["host"] == "0.0.0.0"
    assert kwargs["port"] == 8000


def test_main_starts_openai_compat_without_an_anthropic_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, _ = run_main(monkeypatch, OPENAI_COMPAT)[0]

    reply = TestClient(app).get("/v1/models", headers={"Authorization": "Bearer gw-test"})

    assert [model["id"] for model in reply.json()["data"]] == ["llama3.2"]


def test_main_builds_the_fallback_when_fallback_backend_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[dict[str, Any]] = []
    real_create_app = entry.create_app

    def spy(settings: Any, backend: Any, **kwargs: Any) -> FastAPI:
        received.append(kwargs)
        return real_create_app(settings, backend, **kwargs)

    monkeypatch.setattr(entry, "create_app", spy)

    run_main(monkeypatch, FALLBACK)

    assert received[0]["fallback"].name == "openai_compat"
    assert received[0]["fallback_models"] == ("llama3.2",)


def test_main_builds_no_fallback_without_fallback_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[dict[str, Any]] = []
    real_create_app = entry.create_app

    def spy(settings: Any, backend: Any, **kwargs: Any) -> FastAPI:
        received.append(kwargs)
        return real_create_app(settings, backend, **kwargs)

    monkeypatch.setattr(entry, "create_app", spy)

    run_main(monkeypatch, ANTHROPIC)

    assert received[0]["fallback"] is None


@pytest.mark.parametrize("env", [ANTHROPIC, OPENAI_COMPAT])
def test_startup_logs_do_not_show_keys(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, env: dict[str, str]
) -> None:
    with caplog.at_level(logging.DEBUG):
        run_main(monkeypatch, env)

    for secret in ("sk-ant-test", "gw-test", "sk-compat-test"):
        assert secret not in caplog.text

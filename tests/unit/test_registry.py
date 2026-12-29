"""Specs for build_backend: the setting picks the adapter, and only the setting does."""

import pytest

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.backends.registry import build_backend, build_fallback
from agentgate.config import Settings


def test_anthropic_setting_builds_the_anthropic_adapter() -> None:
    backend = build_backend(
        Settings(
            commit_hash="abc",
            database_url="postgresql://unused",
            gateway_api_key="gw",
            anthropic_api_key="sk-ant",
        )
    )

    assert isinstance(backend, AnthropicBackend)
    assert backend.name == "anthropic"


def test_openai_compat_setting_builds_the_compat_adapter() -> None:
    settings = Settings(
        commit_hash="abc",
        database_url="postgresql://unused",
        gateway_api_key="gw",
        backend="openai_compat",
        openai_compat_base_url="http://ollama:11434/v1",
    )

    backend = build_backend(settings)

    assert isinstance(backend, OpenAICompatBackend)
    assert backend.name == "openai_compat"


def test_missing_settings_for_the_chosen_backend_raise() -> None:
    with pytest.raises(ValueError, match="anthropic"):
        build_backend(
            Settings(commit_hash="abc", database_url="postgresql://unused", gateway_api_key="gw")
        )


def test_fallback_is_none_when_not_configured() -> None:
    assert (
        build_fallback(
            Settings(commit_hash="abc", database_url="postgresql://unused", gateway_api_key="gw")
        )
        is None
    )


def test_fallback_setting_builds_its_own_adapter() -> None:
    settings = Settings(
        commit_hash="abc",
        database_url="postgresql://unused",
        gateway_api_key="gw",
        anthropic_api_key="sk-ant",
        openai_compat_base_url="http://ollama:11434/v1",
        fallback_backend="openai_compat",
    )

    backend = build_fallback(settings)

    assert isinstance(backend, OpenAICompatBackend)

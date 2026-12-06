"""Specs for load_settings."""

import pytest

from agentgate.config import Settings, load_settings

ENV = {
    "AGENTGATE_COMMIT_HASH": "abc1234",
    "DATABASE_URL": "postgresql://user:pass@localhost:5432/agentgate",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "GATEWAY_API_KEY": "gw-test",
}


def test_builds_settings_from_environment() -> None:
    settings = load_settings(ENV)

    assert settings == Settings(
        commit_hash="abc1234",
        database_url="postgresql://user:pass@localhost:5432/agentgate",
        anthropic_api_key="sk-ant-test",
        gateway_api_key="gw-test",
    )


def test_repr_does_not_show_the_anthropic_key() -> None:
    settings = load_settings(ENV)

    assert "sk-ant-test" not in repr(settings)
    assert "gw-test" not in repr(settings)


@pytest.mark.parametrize(
    "missing", ["DATABASE_URL", "AGENTGATE_COMMIT_HASH", "ANTHROPIC_API_KEY", "GATEWAY_API_KEY"]
)
def test_missing_variable_raises_and_names_it(missing: str) -> None:
    env = {name: value for name, value in ENV.items() if name != missing}

    with pytest.raises(ValueError, match=missing):
        load_settings(env)

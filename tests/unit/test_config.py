"""Specs for load_settings."""

import pytest

from agentgate.config import Settings, load_settings

ENV = {
    "AGENTGATE_COMMIT_HASH": "abc1234",
    "DATABASE_URL": "postgresql://user:pass@localhost:5432/agentgate",
    "ANTHROPIC_API_KEY": "sk-ant-test",
    "GATEWAY_API_KEY": "gw-test",
    "TRACE_HASH_KEY": "trace-test-key",
}


def test_builds_settings_from_environment() -> None:
    settings = load_settings(ENV)

    assert settings == Settings(
        commit_hash="abc1234",
        database_url="postgresql://user:pass@localhost:5432/agentgate",
        anthropic_api_key="sk-ant-test",
        gateway_api_key="gw-test",
        trace_hash_key="trace-test-key",
    )


def test_repr_does_not_show_the_anthropic_key() -> None:
    settings = load_settings(ENV)

    assert "sk-ant-test" not in repr(settings)
    assert "gw-test" not in repr(settings)
    assert "trace-test-key" not in repr(settings)


def test_missing_trace_hash_key_fails_at_startup_when_observability_is_on() -> None:
    env = {name: value for name, value in ENV.items() if name != "TRACE_HASH_KEY"}

    with pytest.raises(ValueError, match="TRACE_HASH_KEY is required when OBSERVABILITY is on"):
        load_settings(env)


def test_missing_trace_hash_key_is_fine_when_observability_is_off() -> None:
    env = {name: value for name, value in ENV.items() if name != "TRACE_HASH_KEY"}

    assert load_settings(env | {"OBSERVABILITY": "off"}).trace_hash_key is None


@pytest.mark.parametrize(
    "missing",
    [
        "DATABASE_URL",
        "AGENTGATE_COMMIT_HASH",
        "ANTHROPIC_API_KEY",
        "GATEWAY_API_KEY",
        "TRACE_HASH_KEY",
    ],
)
def test_missing_variable_raises_and_names_it(missing: str) -> None:
    env = {name: value for name, value in ENV.items() if name != missing}

    with pytest.raises(ValueError, match=missing):
        load_settings(env)


def test_backend_defaults_to_anthropic_with_the_default_model() -> None:
    settings = load_settings(ENV)

    assert settings.backend == "anthropic"
    assert settings.served_models == ("claude-haiku-5-5",)


def test_openai_compat_needs_a_base_url_and_not_an_anthropic_key() -> None:
    env = {name: value for name, value in ENV.items() if name != "ANTHROPIC_API_KEY"}
    env |= {"BACKEND": "openai_compat", "OPENAI_COMPAT_BASE_URL": "http://ollama:11434/v1"}

    settings = load_settings(env)

    assert settings.backend == "openai_compat"
    assert settings.openai_compat_base_url == "http://ollama:11434/v1"
    assert settings.anthropic_api_key is None


def test_openai_compat_without_base_url_names_the_variable() -> None:
    with pytest.raises(ValueError, match="OPENAI_COMPAT_BASE_URL"):
        load_settings(ENV | {"BACKEND": "openai_compat"})


def test_unknown_backend_names_the_value() -> None:
    with pytest.raises(ValueError, match="bedrock"):
        load_settings(ENV | {"BACKEND": "bedrock"})


def test_served_models_is_a_comma_separated_list() -> None:
    settings = load_settings(ENV | {"SERVED_MODELS": "llama3.1, qwen2.5 ,"})

    assert settings.served_models == ("llama3.1", "qwen2.5")


@pytest.mark.parametrize("blank", ["BACKEND", "SERVED_MODELS"])
def test_blank_optional_setting_uses_the_default(blank: str) -> None:
    # .env.example ships every name with an empty value.
    assert load_settings(ENV | {blank: ""}) == load_settings(ENV)


@pytest.mark.parametrize(
    ("backend", "blank"),
    [("anthropic", "ANTHROPIC_API_KEY"), ("openai_compat", "OPENAI_COMPAT_BASE_URL")],
)
def test_blank_required_setting_raises_and_names_it(backend: str, blank: str) -> None:
    with pytest.raises(ValueError, match=f"{blank} is required"):
        load_settings(ENV | {"BACKEND": backend, blank: ""})


@pytest.mark.parametrize("key", [{}, {"OPENAI_COMPAT_API_KEY": ""}])
def test_openai_compat_key_is_optional(key: dict[str, str]) -> None:
    env = ENV | {"BACKEND": "openai_compat", "OPENAI_COMPAT_BASE_URL": "http://ollama:11434/v1"}

    assert load_settings(env | key).openai_compat_api_key is None


def test_repr_does_not_show_the_openai_compat_key() -> None:
    settings = load_settings(ENV | {"OPENAI_COMPAT_API_KEY": "sk-compat-test"})

    assert settings.openai_compat_api_key == "sk-compat-test"
    assert "sk-compat-test" not in repr(settings)


@pytest.mark.parametrize(
    "bad",
    [
        {"BACKEND": "bedrock"},
        {"BACKEND": "openai_compat"},
        {"ANTHROPIC_API_KEY": ""},
        {"DATABASE_URL": ""},
    ],
)
def test_startup_errors_do_not_show_keys(bad: dict[str, str]) -> None:
    env = ENV | {"OPENAI_COMPAT_API_KEY": "sk-compat-test"} | bad

    with pytest.raises(ValueError) as error:
        load_settings(env)

    for secret in ("sk-ant-test", "gw-test", "sk-compat-test"):
        assert secret not in str(error.value)


def test_fallback_backend_is_read_when_set() -> None:
    env = ENV | {"FALLBACK_BACKEND": "openai_compat", "OPENAI_COMPAT_BASE_URL": "http://o:11434/v1"}

    settings = load_settings(env)

    assert settings.fallback_backend == "openai_compat"
    assert settings.openai_compat_base_url == "http://o:11434/v1"


def test_fallback_backend_is_none_when_unset() -> None:
    assert load_settings(ENV).fallback_backend is None


def test_fallback_backend_must_be_a_known_backend() -> None:
    with pytest.raises(ValueError, match="FALLBACK_BACKEND|BACKEND"):
        load_settings(ENV | {"FALLBACK_BACKEND": "gemini"})


def test_fallback_backend_needs_its_own_settings() -> None:
    with pytest.raises(ValueError, match="OPENAI_COMPAT_BASE_URL"):
        load_settings(ENV | {"FALLBACK_BACKEND": "openai_compat"})


def test_session_store_defaults_to_memory_with_one_hour_pending_ttl() -> None:
    settings = load_settings(ENV)

    assert settings.session_store == "memory"
    assert settings.redis_url is None
    assert settings.pending_call_ttl_seconds == 3600


def test_redis_session_store_requires_redis_url() -> None:
    with pytest.raises(ValueError, match="REDIS_URL"):
        load_settings({**ENV, "SESSION_STORE": "redis"})


def test_unknown_session_store_is_rejected() -> None:
    with pytest.raises(ValueError, match="SESSION_STORE"):
        load_settings({**ENV, "SESSION_STORE": "sqlite"})


@pytest.mark.parametrize(("text", "seconds"), [("90s", 90), ("15m", 900), ("1h", 3600)])
def test_pending_call_ttl_parses_seconds_minutes_and_hours(text: str, seconds: int) -> None:
    settings = load_settings({**ENV, "PENDING_CALL_TTL": text})

    assert settings.pending_call_ttl_seconds == seconds


def test_pending_call_ttl_rejects_a_bare_number() -> None:
    with pytest.raises(ValueError, match="PENDING_CALL_TTL"):
        load_settings({**ENV, "PENDING_CALL_TTL": "3600"})


@pytest.mark.parametrize("text", ["0s", "0m", "0h", "0", "-5s", "-1h"])
def test_pending_call_ttl_rejects_zero_and_negative(text: str) -> None:
    with pytest.raises(ValueError, match="PENDING_CALL_TTL"):
        load_settings({**ENV, "PENDING_CALL_TTL": text})


def test_observability_defaults_to_on() -> None:
    assert load_settings(ENV).observability == "on"


def test_observability_off_is_read() -> None:
    assert load_settings(ENV | {"OBSERVABILITY": "off"}).observability == "off"


def test_blank_observability_means_the_default() -> None:
    assert load_settings(ENV | {"OBSERVABILITY": ""}).observability == "on"


@pytest.mark.parametrize("value", ["maybe", "true", "OFF"])
def test_observability_rejects_unknown_values_and_names_the_value(value: str) -> None:
    with pytest.raises(ValueError, match="OBSERVABILITY") as excinfo:
        load_settings(ENV | {"OBSERVABILITY": value})
    assert repr(value) in str(excinfo.value)


def test_otlp_endpoint_is_read_and_defaults_to_none() -> None:
    assert load_settings(ENV).otel_endpoint is None
    endpoint = "http://otel-collector:4318"
    assert load_settings(ENV | {"OTEL_EXPORTER_OTLP_ENDPOINT": endpoint}).otel_endpoint == endpoint


def test_conversation_idle_ttl_defaults_to_24h_and_parses_a_duration() -> None:
    assert load_settings(ENV).conversation_idle_ttl_seconds == 86400
    two_hours = load_settings(ENV | {"CONVERSATION_IDLE_TTL": "2h"})
    assert two_hours.conversation_idle_ttl_seconds == 7200


def test_conversation_idle_ttl_rejects_a_bare_number() -> None:
    with pytest.raises(ValueError, match="CONVERSATION_IDLE_TTL"):
        load_settings(ENV | {"CONVERSATION_IDLE_TTL": "3600"})

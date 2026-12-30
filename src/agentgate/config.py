"""Settings. Passed into constructors; never read from module-level globals."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field

BACKEND_NAMES = ("anthropic", "openai_compat")
SESSION_STORE_NAMES = ("memory", "redis")
OBSERVABILITY_MODES = ("on", "off")
DEFAULT_SERVED_MODELS = ("claude-haiku-5-5",)


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the app.

    commit_hash: the git commit the image was built from. GET /version returns it.
    database_url: Postgres connection string.
    gateway_api_key: the key clients must send as Authorization: Bearer. Hidden from repr.
    backend: which adapter serves requests: "anthropic" or "openai_compat".
    served_models: the model names GET /v1/models advertises. A request for any other name
        gets a 404 (model_not_found) before any upstream call.
    anthropic_api_key: key for the Anthropic API. Hidden from repr.
    openai_compat_base_url: base URL of an OpenAI-compatible endpoint, including /v1.
    openai_compat_api_key: optional key for that endpoint. Hidden from repr.

    Learn: frozen dataclasses (dataclasses module docs).
    """

    commit_hash: str
    database_url: str
    gateway_api_key: str = field(repr=False)
    backend: str = "anthropic"
    served_models: tuple[str, ...] = DEFAULT_SERVED_MODELS
    anthropic_api_key: str | None = field(default=None, repr=False)
    openai_compat_base_url: str | None = None
    openai_compat_api_key: str | None = field(default=None, repr=False)
    fallback_backend: str | None = None
    session_store: str = "memory"
    redis_url: str | None = field(default=None, repr=False)
    pending_call_ttl_seconds: int = 3600
    observability: str = "on"
    otel_endpoint: str | None = None
    trace_hash_key: str | None = field(default=None, repr=False)
    conversation_idle_ttl_seconds: int = 86400


def load_settings(env: Mapping[str, str]) -> Settings:
    """Build Settings from an environment mapping (pass os.environ from the caller).

    Always reads DATABASE_URL, AGENTGATE_COMMIT_HASH, and GATEWAY_API_KEY. Reads BACKEND
    (default "anthropic"), then the variables that backend needs: ANTHROPIC_API_KEY for
    "anthropic", OPENAI_COMPAT_BASE_URL for "openai_compat". Optional: OPENAI_COMPAT_API_KEY,
    and SERVED_MODELS (comma-separated).

    FALLBACK_BACKEND (optional) names a second backend, tried when the first keeps failing
    before its first chunk. It needs the same variables as the backend it names.

    TRACE_HASH_KEY is required when OBSERVABILITY is on (the default). It keys the
    conversation fingerprints (ADR 0012).

    Failure modes: raises ValueError naming the variable if a required one is empty, or
    naming the value if BACKEND or FALLBACK_BACKEND is not a known backend.

    Learn: the 12-factor config section on environment variables.
    """
    backend = env.get("BACKEND") or "anthropic"
    if backend not in BACKEND_NAMES:
        raise ValueError(f"BACKEND must be one of {', '.join(BACKEND_NAMES)}, got {backend!r}")
    fallback = env.get("FALLBACK_BACKEND") or None
    if fallback is not None and fallback not in BACKEND_NAMES:
        raise ValueError(
            f"FALLBACK_BACKEND must be one of {', '.join(BACKEND_NAMES)}, got {fallback!r}"
        )
    observability = env.get("OBSERVABILITY") or "on"
    if observability not in OBSERVABILITY_MODES:
        raise ValueError(
            f"OBSERVABILITY must be one of {', '.join(OBSERVABILITY_MODES)}, got {observability!r}"
        )

    trace_hash_key = env.get("TRACE_HASH_KEY") or None
    if observability == "on" and trace_hash_key is None:
        raise ValueError("TRACE_HASH_KEY is required when OBSERVABILITY is on")

    required = ["DATABASE_URL", "AGENTGATE_COMMIT_HASH", "GATEWAY_API_KEY", _key_for(backend)]
    if fallback is not None:
        required.append(_key_for(fallback))
    for name in required:
        if not env.get(name):
            raise ValueError(f"{name} is required")

    served = (env.get("SERVED_MODELS") or "").split(",")
    served_models = tuple(name.strip() for name in served if name.strip()) or DEFAULT_SERVED_MODELS

    session_store = env.get("SESSION_STORE") or "memory"
    if session_store not in SESSION_STORE_NAMES:
        raise ValueError(
            f"SESSION_STORE must be one of {', '.join(SESSION_STORE_NAMES)}, got {session_store!r}"
        )
    redis_url = env.get("REDIS_URL") or None
    if session_store == "redis" and redis_url is None:
        raise ValueError("REDIS_URL is required when SESSION_STORE is redis")

    return Settings(
        commit_hash=env["AGENTGATE_COMMIT_HASH"],
        database_url=env["DATABASE_URL"],
        gateway_api_key=env["GATEWAY_API_KEY"],
        backend=backend,
        served_models=served_models,
        anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
        openai_compat_base_url=env.get("OPENAI_COMPAT_BASE_URL") or None,
        openai_compat_api_key=env.get("OPENAI_COMPAT_API_KEY") or None,
        fallback_backend=fallback,
        session_store=session_store,
        redis_url=redis_url,
        pending_call_ttl_seconds=_parse_duration(
            env.get("PENDING_CALL_TTL") or "1h", "PENDING_CALL_TTL"
        ),
        observability=observability,
        otel_endpoint=env.get("OTEL_EXPORTER_OTLP_ENDPOINT") or None,
        trace_hash_key=trace_hash_key,
        conversation_idle_ttl_seconds=_parse_duration(
            env.get("CONVERSATION_IDLE_TTL") or "24h", "CONVERSATION_IDLE_TTL"
        ),
    )


def _parse_duration(text: str, name: str) -> int:
    """Seconds from a duration like 90s, 15m or 1h. A bare number and zero are rejected."""
    match = re.fullmatch(r"(\d+)([smh])", text)
    if match is None:
        raise ValueError(f"{name} must look like 90s, 15m or 1h, got {text!r}")
    seconds = int(match[1]) * {"s": 1, "m": 60, "h": 3600}[match[2]]
    if seconds <= 0:
        raise ValueError(f"{name} must be greater than zero, got {text!r}")
    return seconds


def _key_for(backend: str) -> str:
    """The variable a backend needs: its key, or for openai_compat, its base URL."""
    return "ANTHROPIC_API_KEY" if backend == "anthropic" else "OPENAI_COMPAT_BASE_URL"

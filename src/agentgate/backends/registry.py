"""Build the backend the settings name. The only module that knows every adapter.

To add a provider: write its adapter, add its name to config.BACKEND_NAMES, and add
a branch here. Routes, the app, and the ledger do not change.
"""

from agentgate.backends.anthropic import AnthropicBackend
from agentgate.backends.base import Backend
from agentgate.backends.openai_compat import OpenAICompatBackend
from agentgate.config import Settings


def build_backend(settings: Settings) -> Backend:
    """Return the adapter for settings.backend. Raises ValueError if its settings are missing."""
    return _build(settings, settings.backend)


def build_fallback(settings: Settings) -> Backend | None:
    """Return the adapter for settings.fallback_backend, or None when no fallback is set."""
    if settings.fallback_backend is None:
        return None
    return _build(settings, settings.fallback_backend)


def _build(settings: Settings, name: str) -> Backend:
    if name == "anthropic" and settings.anthropic_api_key:
        return AnthropicBackend(api_key=settings.anthropic_api_key)
    if name == "openai_compat" and settings.openai_compat_base_url:
        return OpenAICompatBackend(
            base_url=settings.openai_compat_base_url,
            api_key=settings.openai_compat_api_key,
        )
    raise ValueError(f"backend {name!r} is not configured")

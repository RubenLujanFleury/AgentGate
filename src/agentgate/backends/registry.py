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
    if settings.backend == "anthropic" and settings.anthropic_api_key:
        return AnthropicBackend(api_key=settings.anthropic_api_key)
    if settings.backend == "openai_compat" and settings.openai_compat_base_url:
        return OpenAICompatBackend(
            base_url=settings.openai_compat_base_url,
            api_key=settings.openai_compat_api_key,
        )
    raise ValueError(f"backend {settings.backend!r} is not configured")

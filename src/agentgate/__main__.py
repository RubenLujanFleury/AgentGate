"""Entry point: `python -m agentgate`. Used by `make run` and the Dockerfile.

Not in the planning doc's tree. Added because uvicorn needs a runnable entry,
and create_app takes settings and a backend as arguments, so something has to build them.

"""

import logging
import os

import uvicorn

from agentgate.api.app import create_app
from agentgate.backends.anthropic import AnthropicBackend
from agentgate.config import load_settings
from agentgate.storage.postgres import PostgresLedger

# The models this gateway advertises on GET /v1/models. Routing and aliases come in Week 6.
SERVED_MODELS = ("claude-haiku-5-5",)


def main() -> None:
    """Load settings from os.environ, build the app, and serve it on 0.0.0.0:8000.

    Contract: serves until stopped. Host and port are fixed for Week 1.

    Learn: uvicorn's programmatic API (uvicorn.run).
    """
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = load_settings(os.environ)
    backend = AnthropicBackend(api_key=settings.anthropic_api_key)
    app = create_app(
        settings,
        backend,
        served_models=SERVED_MODELS,
        ledger=PostgresLedger(settings.database_url),
        backend_name="anthropic",
    )
    uvicorn.run(app, port=8000, host="0.0.0.0", log_level="info")


if __name__ == "__main__":
    main()

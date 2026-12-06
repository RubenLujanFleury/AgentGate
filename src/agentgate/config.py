"""Settings. Passed into constructors; never read from module-level globals."""

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True)
class Settings:
    """Runtime settings for the app.

    commit_hash: the git commit the image was built from. GET /version returns it.
    database_url: Postgres connection string.
    anthropic_api_key: key for the Anthropic API. Hidden from repr so logs never show it.
    gateway_api_key: the key clients must send as Authorization: Bearer. Hidden from repr.

    Learn: frozen dataclasses (dataclasses module docs).
    """

    commit_hash: str
    database_url: str
    anthropic_api_key: str = field(repr=False)
    gateway_api_key: str = field(repr=False)


def load_settings(env: Mapping[str, str]) -> Settings:
    """Build Settings from an environment mapping (pass os.environ from the caller).

    Reads AGENTGATE_COMMIT_HASH, DATABASE_URL, ANTHROPIC_API_KEY, and GATEWAY_API_KEY.

    Failure modes: raises ValueError naming the variable if any one is missing.

    Learn: the 12-factor config section on environment variables.
    """

    for name in ("DATABASE_URL", "AGENTGATE_COMMIT_HASH", "ANTHROPIC_API_KEY", "GATEWAY_API_KEY"):
        if name not in env:
            raise ValueError(f"{name} is required")

    return Settings(
        commit_hash=env["AGENTGATE_COMMIT_HASH"],
        database_url=env["DATABASE_URL"],
        anthropic_api_key=env["ANTHROPIC_API_KEY"],
        gateway_api_key=env["GATEWAY_API_KEY"],
    )

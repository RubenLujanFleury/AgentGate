"""Shared test setup."""

import pytest

from agentgate.resilience import retry


@pytest.fixture(autouse=True)
def _no_retry_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry waits never sleep in tests. A test that checks a wait replaces this stub."""

    async def instant(seconds: float) -> None:
        return None

    monkeypatch.setattr(retry, "_pause", instant)

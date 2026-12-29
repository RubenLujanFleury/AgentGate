"""Specs for the Postgres ledger against a real database (NFR-26).

Skipped unless TEST_DATABASE_URL is set, for example:
    docker run --rm -d -p 5433:5432 -e POSTGRES_PASSWORD=test postgres:16
    TEST_DATABASE_URL=postgresql://postgres:test@localhost:5433/postgres \\
        uv run pytest tests/integration
"""

import asyncio
import os

import psycopg
import pytest

from agentgate.storage.ledger import LedgerRow
from agentgate.storage.postgres import PostgresLedger

URL = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(URL is None, reason="TEST_DATABASE_URL is not set")


def _row(request_id: str) -> LedgerRow:
    return LedgerRow(
        request_id=request_id,
        key_id=None,
        ingress_format="openai",
        requested_model="claude-haiku-5-5",
        served_model="claude-haiku-5-5",
        backend="anthropic",
        status=200,
        input_tokens=3,
        output_tokens=2,
        cost=None,
        total_latency_ms=12.5,
        time_to_first_token_ms=None,
        fallback_used=False,
        partial=False,
    )


async def _record_one(url: str, request_id: str) -> None:
    ledger = PostgresLedger(url)
    try:
        await ledger.record(_row(request_id))
    finally:
        await ledger.close()


def _run(url: str, request_id: str) -> None:
    # psycopg's async mode can't run on Windows' default ProactorEventLoop.
    asyncio.run(_record_one(url, request_id), loop_factory=asyncio.SelectorEventLoop)


def test_record_writes_one_row_with_every_field_and_survives_a_second_start() -> None:
    assert URL is not None
    _run(URL, "req-write-test")
    _run(URL, "req-second-start")  # a fresh PostgresLedger re-runs the migration

    with psycopg.connect(URL) as conn:
        found = conn.execute(
            "SELECT request_id, requested_model, served_model, backend, status, "
            "input_tokens, output_tokens, total_latency_ms, fallback_used, partial, outcome "
            "FROM ledger WHERE request_id = %s",
            ("req-write-test",),
        ).fetchall()

    assert found == [
        (
            "req-write-test",
            "claude-haiku-5-5",
            "claude-haiku-5-5",
            "anthropic",
            200,
            3,
            2,
            12.5,
            False,
            False,
            None,
        )
    ]

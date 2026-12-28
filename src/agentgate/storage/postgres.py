"""Postgres ledger: the durable store for LedgerRow. Schema is migrations/0001_ledger.sql.

The pool opens on the first write, not at construction, so it binds to the event loop
the server runs on (uvicorn creates its own loop).
"""

import asyncio
import dataclasses
from pathlib import Path

from psycopg_pool import AsyncConnectionPool

from agentgate.storage.ledger import LedgerRow

MIGRATION_0001 = (Path(__file__).parent / "migrations" / "0001_ledger.sql").read_text()
MIGRATION_0002 = (Path(__file__).parent / "migrations" / "0002_outcome.sql").read_text()

INSERT = """
INSERT INTO ledger (
    request_id, key_id, ingress_format, requested_model, served_model, backend, status,
    input_tokens, output_tokens, cost, total_latency_ms, time_to_first_token_ms,
    fallback_used, partial, outcome
) VALUES (
    %(request_id)s, %(key_id)s, %(ingress_format)s, %(requested_model)s, %(served_model)s,
    %(backend)s, %(status)s, %(input_tokens)s, %(output_tokens)s, %(cost)s,
    %(total_latency_ms)s, %(time_to_first_token_ms)s, %(fallback_used)s, %(partial)s,
    %(outcome)s
)
"""


class PostgresLedger:
    """Writes LedgerRow to Postgres. Migrates the schema on first use.

    Contract:
    - record() inserts exactly one row.
    - Errors from the database propagate to the caller.

    ponytail: one pool of up to 5 connections, no retry. Add retries when the ledger
    must survive a database restart without losing rows.
    """

    def __init__(self, conninfo: str) -> None:
        self._conninfo = conninfo
        self._pool = self._new_pool()
        self._lock = asyncio.Lock()
        self._ready = False

    def _new_pool(self) -> AsyncConnectionPool:
        return AsyncConnectionPool(self._conninfo, min_size=1, max_size=5, open=False)

    async def _ensure_ready(self) -> None:
        if self._ready:
            return
        async with self._lock:
            if self._ready:
                return
            try:
                await self._pool.open(wait=True)
                async with self._pool.connection() as conn:
                    await conn.execute(MIGRATION_0001)
                    await conn.execute(MIGRATION_0002)
            except Exception:
                # A pool that failed to open is closed and can't be reopened, so the next
                # request needs a fresh one or it fails with "pool already opened".
                self._pool = self._new_pool()
                raise
            self._ready = True

    async def record(self, row: LedgerRow) -> None:
        await self._ensure_ready()
        async with self._pool.connection() as conn:
            await conn.execute(INSERT, dataclasses.asdict(row))

    async def close(self) -> None:
        if self._ready:
            await self._pool.close()

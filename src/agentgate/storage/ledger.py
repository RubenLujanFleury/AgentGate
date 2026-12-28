"""The request ledger: one row for each request that reaches the chat route.

Imports only the standard library. The Postgres implementation comes later
(migration 0001); the in-memory one is for tests and local runs.
"""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class LedgerRow:
    request_id: str
    key_id: str | None  # None until per-key auth (Week 7)
    ingress_format: str
    requested_model: str
    served_model: str | None
    backend: str | None
    status: int
    input_tokens: int | None
    output_tokens: int | None
    cost: float | None  # None until the model registry holds prices
    total_latency_ms: float
    time_to_first_token_ms: float | None  # None for non-streaming replies
    fallback_used: bool
    partial: bool
    outcome: str | None = None  # "error" for an agent timeout; None otherwise (migration 0002)


class Ledger(Protocol):
    """Stores ledger rows.

    Contract:
    - record() stores exactly the row it is given.
    """

    async def record(self, row: LedgerRow) -> None:
        raise NotImplementedError


class InMemoryLedger:
    """Keeps rows in a list. Lost when the process exits."""

    def __init__(self) -> None:
        self.rows: list[LedgerRow] = []

    async def record(self, row: LedgerRow) -> None:
        self.rows.append(row)

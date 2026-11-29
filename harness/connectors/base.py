"""The connector contract.

Four methods, and nothing about HTTP in any of them. A large share of ERP
configuration has no usable API -- you drive the UI with ABAP/X++ behind it --
so the runtime must never learn how the target is reached. ``apply`` takes an
idempotency key as a first-class argument because the runtime, not the
connector, owns replay safety.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class Connector(Protocol):
    name: str

    def describe(self) -> dict[str, Any]:
        """Capability map: entities, fields, supported operations."""

    def read(self, table: str, entity_id: str | None = None) -> Any:
        """Read current state. Never mutates, never needs an idempotency key."""

    def apply(self, op: str, args: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        """Perform one operation at most once for the given key."""

    def reset(self) -> None:
        """Return the target to an empty state. Test fixtures only."""


class OperationError(Exception):
    """The target rejected the operation on its own terms (4xx-shaped).

    Not retryable: trying again will be rejected identically.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class TransientError(Exception):
    """The target was unreachable or failed in a way that may not recur.

    Retryable, and safe to retry only because the idempotency key is reused.
    """

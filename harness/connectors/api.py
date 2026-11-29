"""REST connector for the mock ERP.

The only file in the harness that knows the ERP speaks HTTP. A UI connector
(stretch goal) implements the same four methods against the same mock and must
produce an identical final state.
"""

from __future__ import annotations

from typing import Any, Callable

import httpx

from .base import OperationError, TransientError

# op name -> (method, url template, which args go in the path)
ROUTES: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "create_customer": ("POST", "/customers", ()),
    "create_item": ("POST", "/items", ()),
    "update_item": ("PATCH", "/items/{item_id}", ("item_id",)),
    "create_price_list": ("POST", "/price-lists", ()),
    "add_price_entry": ("POST", "/price-lists/{list_id}/entries", ("list_id",)),
    "add_price_override": ("POST", "/price-lists/{list_id}/overrides", ("list_id",)),
    "create_approval_rule": ("POST", "/approval-rules", ()),
    "create_period": ("POST", "/periods", ()),
    "close_period": ("POST", "/periods/{period_id}/close", ("period_id",)),
    "create_order": ("POST", "/orders", ()),
}

# Operations that cannot be undone from the outside, and so need a gate.
DESTRUCTIVE = {"close_period", "update_item"}


class ApiConnector:
    name = "api"

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:8099",
        client: httpx.Client | None = None,
        timeout: float = 10.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(base_url=self.base_url, timeout=timeout)

    # ------------------------------------------------------------------ reads

    def describe(self) -> dict[str, Any]:
        return self._request("GET", "/describe")

    def read(self, table: str, entity_id: str | None = None) -> Any:
        if entity_id is None:
            return self._request("GET", f"/entities/{table}")["rows"]
        return self._request("GET", f"/entities/{table}/{entity_id}")

    def audit(self) -> list[dict[str, Any]]:
        return self._request("GET", "/audit")["entries"]

    def reset(self) -> None:
        self._request("POST", "/_reset")

    # ------------------------------------------------------------------ write

    def apply(self, op: str, args: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        if op not in ROUTES:
            raise OperationError(f"unknown operation {op!r}")
        method, template, path_args = ROUTES[op]
        payload = dict(args)
        path = template.format(**{name: payload.pop(name) for name in path_args})
        response = self._send(
            method, path, json=payload or None, headers={"Idempotency-Key": idempotency_key}
        )
        return {
            "result": response.json(),
            "replayed": response.headers.get("X-Idempotent-Replay") == "true",
            "status": response.status_code,
        }

    # --------------------------------------------------------------- plumbing

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:  # connection refused, read timeout, ...
            raise TransientError(f"{method} {path}: {exc}") from exc
        if response.status_code >= 500:
            raise TransientError(f"{method} {path}: HTTP {response.status_code}")
        if response.status_code >= 400:
            raise OperationError(
                f"{method} {path}: HTTP {response.status_code} {response.text[:300]}",
                status=response.status_code,
            )
        return response

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        return self._send(method, path, **kwargs).json()

    def close(self) -> None:
        self._client.close()


def connector_factory(base_url: str) -> Callable[[], ApiConnector]:
    return lambda: ApiConnector(base_url)

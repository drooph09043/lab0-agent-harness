"""The HTTP surface of the mock ERP.

Order-to-cash only: customers, items, price lists, approval rules, orders, GL
postings and periods. Every mutating endpoint *requires* an Idempotency-Key --
that is the house rule the whole harness rests on, so the ERP enforces it rather
than trusting callers to remember.
"""

from __future__ import annotations

import os
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field

from .store import Conflict, Store, now_iso
from .ui import FORM_SPECS, REF_FIELD, register_ui

DEFAULT_DATA_DIR = os.environ.get("MOCKERP_DATA_DIR", os.path.join(".runs", "erp"))

AR_ACCOUNT = "1200-AR"
REVENUE_ACCOUNT = "4000-REVENUE"

OPERATIONS = {
    "create_customer",
    "create_item",
    "update_item",
    "create_price_list",
    "add_price_entry",
    "add_price_override",
    "create_approval_rule",
    "create_period",
    "close_period",
    "create_order",
}


# -------------------------------------------------------------------- schemas


class CustomerIn(BaseModel):
    id: str
    name: str
    credit_limit: float = Field(ge=0)
    payment_terms: Literal["NET15", "NET30", "NET45", "NET60", "PREPAID"]
    active: bool = True


class ItemIn(BaseModel):
    id: str
    name: str
    tax_class: Literal["STANDARD", "REDUCED", "EXEMPT"]
    base_price: float = Field(ge=0)
    active: bool = True


class ItemPatch(BaseModel):
    name: str | None = None
    tax_class: Literal["STANDARD", "REDUCED", "EXEMPT"] | None = None
    base_price: float | None = Field(default=None, ge=0)
    active: bool | None = None


class PriceListIn(BaseModel):
    id: str
    name: str
    currency: str = "INR"


class PriceEntryIn(BaseModel):
    item_id: str
    price: float = Field(ge=0)


class PriceOverrideIn(BaseModel):
    customer_id: str
    item_id: str
    price: float = Field(ge=0)


class ApprovalRuleIn(BaseModel):
    id: str
    name: str
    threshold: float = Field(ge=0)
    route_to: str
    active: bool = True


class OrderLineIn(BaseModel):
    item_id: str
    qty: int = Field(gt=0)


class OrderIn(BaseModel):
    customer_id: str
    lines: list[OrderLineIn] = Field(min_length=1)
    price_list_id: str | None = None
    period: str | None = None


class PeriodIn(BaseModel):
    id: str
    status: Literal["OPEN", "CLOSED"] = "OPEN"


# ------------------------------------------------------------------------ app


def create_app(data_dir: str | None = None) -> FastAPI:
    store = Store(data_dir or DEFAULT_DATA_DIR)
    app = FastAPI(title="mockerp", version="0.1.0")
    app.state.store = store

    def idem_key(
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> str:
        if not idempotency_key:
            raise HTTPException(
                status_code=428,
                detail="Idempotency-Key header is required on every mutating call",
            )
        return idempotency_key

    Key = Depends(idem_key)

    def commit(response: Response, key: str, action: str, request: Any, fn) -> Any:
        try:
            body, replayed = store.idempotent(key, action, request, fn)
        except Conflict as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        response.headers["X-Idempotent-Replay"] = "true" if replayed else "false"
        return body

    def require(table: str, entity_id: str) -> dict[str, Any]:
        row = store.tables[table].get(entity_id)
        if row is None:
            raise HTTPException(404, f"{table[:-1]} {entity_id!r} not found")
        return row

    # --------------------------------------------------------------- discovery

    @app.get("/describe")
    def describe() -> dict[str, Any]:
        """Machine-readable capability map; Connector.describe() reads this."""
        return {
            "system": "mockerp",
            "domain": "order-to-cash",
            "entities": {
                "customers": ["id", "name", "credit_limit", "payment_terms", "active"],
                "items": ["id", "name", "tax_class", "base_price", "active"],
                "price_lists": ["id", "name", "currency", "entries", "overrides"],
                "approval_rules": ["id", "name", "threshold", "route_to", "active"],
                "orders": ["id", "customer_id", "lines", "total", "status", "reason"],
                "gl_postings": ["id", "order_id", "amount", "debit", "credit", "period"],
                "periods": ["id", "status"],
            },
            "operations": sorted(OPERATIONS),
            "destructive": ["close_period", "update_item"],
            "idempotency": {"header": "Idempotency-Key", "required": True},
            # The UI path cannot set a header, so it carries the key in a
            # reference field instead. Published so a connector can discover
            # the form contract rather than hardcoding it.
            "ui_forms": FORM_SPECS,
            "ui_reference_field": REF_FIELD,
        }

    @app.get("/entities/{table}")
    def list_entities(table: str) -> dict[str, Any]:
        if table not in store.tables:
            raise HTTPException(404, f"unknown table {table!r}")
        return {"table": table, "rows": list(store.tables[table].values())}

    @app.get("/entities/{table}/{entity_id}")
    def get_entity(table: str, entity_id: str) -> dict[str, Any]:
        if table not in store.tables:
            raise HTTPException(404, f"unknown table {table!r}")
        return require(table, entity_id)

    @app.get("/audit")
    def audit() -> dict[str, Any]:
        return {"entries": store.audit_entries()}

    @app.get("/references/{reference}")
    def get_by_reference(reference: str) -> Any:
        """Look up a document by the reference it was written with.

        This is what makes the UI path safe to retry. A browser cannot send an
        Idempotency-Key header, so the key travels in a visible reference field
        and the connector asks this endpoint "did my last submit land?" before
        filling a form again. Real systems answer the same question through SAP
        document reference fields or NetSuite's externalId.
        """
        hit = store.idempotency.get(reference)
        if hit is None:
            raise HTTPException(404, f"no document carries reference {reference!r}")
        return hit["body"]

    @app.post("/_reset")
    def reset() -> dict[str, str]:
        """Test-harness only. A real ERP has no such button, which is the point."""
        store.reset()
        return {"status": "reset"}

    # ----------------------------------------------------------------- masters

    @app.post("/customers", status_code=201)
    def create_customer(body: CustomerIn, response: Response, key: str = Key):
        def apply() -> dict[str, Any]:
            if body.id in store.tables["customers"]:
                raise HTTPException(409, f"customer {body.id!r} already exists")
            row = body.model_dump()
            store.tables["customers"][body.id] = row
            return {
                "body": row,
                "entity": "customers",
                "entity_id": body.id,
                "before": None,
                "after": row,
            }

        return commit(response, key, "customer.create", body.model_dump(), apply)

    @app.post("/items", status_code=201)
    def create_item(body: ItemIn, response: Response, key: str = Key):
        def apply() -> dict[str, Any]:
            if body.id in store.tables["items"]:
                raise HTTPException(409, f"item {body.id!r} already exists")
            row = body.model_dump()
            store.tables["items"][body.id] = row
            return {
                "body": row,
                "entity": "items",
                "entity_id": body.id,
                "before": None,
                "after": row,
            }

        return commit(response, key, "item.create", body.model_dump(), apply)

    @app.patch("/items/{item_id}")
    def patch_item(item_id: str, body: ItemPatch, response: Response, key: str = Key):
        request = {"item_id": item_id, **body.model_dump(exclude_none=True)}

        def apply() -> dict[str, Any]:
            row = require("items", item_id)
            before = dict(row)
            row.update(body.model_dump(exclude_none=True))
            return {
                "body": row,
                "entity": "items",
                "entity_id": item_id,
                "before": before,
                "after": dict(row),
            }

        return commit(response, key, "item.update", request, apply)

    @app.post("/price-lists", status_code=201)
    def create_price_list(body: PriceListIn, response: Response, key: str = Key):
        def apply() -> dict[str, Any]:
            if body.id in store.tables["price_lists"]:
                raise HTTPException(409, f"price list {body.id!r} already exists")
            row = {**body.model_dump(), "entries": {}, "overrides": {}}
            store.tables["price_lists"][body.id] = row
            return {
                "body": row,
                "entity": "price_lists",
                "entity_id": body.id,
                "before": None,
                "after": row,
            }

        return commit(response, key, "price_list.create", body.model_dump(), apply)

    @app.post("/price-lists/{list_id}/entries", status_code=201)
    def add_price_entry(
        list_id: str, body: PriceEntryIn, response: Response, key: str = Key
    ):
        request = {"list_id": list_id, **body.model_dump()}

        def apply() -> dict[str, Any]:
            row = require("price_lists", list_id)
            require("items", body.item_id)
            before = dict(row["entries"])
            row["entries"][body.item_id] = body.price
            return {
                "body": row,
                "entity": "price_lists",
                "entity_id": list_id,
                "before": {"entries": before},
                "after": {"entries": dict(row["entries"])},
            }

        return commit(response, key, "price_list.entry.add", request, apply)

    @app.post("/price-lists/{list_id}/overrides", status_code=201)
    def add_price_override(
        list_id: str, body: PriceOverrideIn, response: Response, key: str = Key
    ):
        request = {"list_id": list_id, **body.model_dump()}

        def apply() -> dict[str, Any]:
            row = require("price_lists", list_id)
            require("customers", body.customer_id)
            require("items", body.item_id)
            before = dict(row["overrides"])
            row["overrides"][f"{body.customer_id}:{body.item_id}"] = body.price
            return {
                "body": row,
                "entity": "price_lists",
                "entity_id": list_id,
                "before": {"overrides": before},
                "after": {"overrides": dict(row["overrides"])},
            }

        return commit(response, key, "price_list.override.add", request, apply)

    @app.post("/approval-rules", status_code=201)
    def create_approval_rule(body: ApprovalRuleIn, response: Response, key: str = Key):
        def apply() -> dict[str, Any]:
            if body.id in store.tables["approval_rules"]:
                raise HTTPException(409, f"approval rule {body.id!r} already exists")
            row = body.model_dump()
            store.tables["approval_rules"][body.id] = row
            return {
                "body": row,
                "entity": "approval_rules",
                "entity_id": body.id,
                "before": None,
                "after": row,
            }

        return commit(response, key, "approval_rule.create", body.model_dump(), apply)

    @app.post("/periods", status_code=201)
    def create_period(body: PeriodIn, response: Response, key: str = Key):
        def apply() -> dict[str, Any]:
            row = body.model_dump()
            store.tables["periods"][body.id] = row
            return {
                "body": row,
                "entity": "periods",
                "entity_id": body.id,
                "before": None,
                "after": row,
            }

        return commit(response, key, "period.create", body.model_dump(), apply)

    @app.post("/periods/{period_id}/close")
    def close_period(period_id: str, response: Response, key: str = Key):
        """Destructive: blocks back-dated postings for everyone, with no undo."""
        request = {"period_id": period_id}

        def apply() -> dict[str, Any]:
            row = require("periods", period_id)
            before = dict(row)
            row["status"] = "CLOSED"
            row["closed_at"] = now_iso()
            return {
                "body": row,
                "entity": "periods",
                "entity_id": period_id,
                "before": before,
                "after": dict(row),
            }

        return commit(response, key, "period.close", request, apply)

    # ------------------------------------------------------------------ orders

    def resolve_price(
        price_list: dict[str, Any] | None, customer_id: str, item: dict[str, Any]
    ) -> float:
        """Customer override wins, then the price-list entry, then the base price."""
        if price_list is not None:
            override = price_list["overrides"].get(f"{customer_id}:{item['id']}")
            if override is not None:
                return float(override)
            entry = price_list["entries"].get(item["id"])
            if entry is not None:
                return float(entry)
        return float(item["base_price"])

    @app.post("/orders", status_code=201)
    def create_order(body: OrderIn, response: Response, key: str = Key):
        """Always records an order. Rejections are *state*, not HTTP errors, so
        every task outcome stays checkable from the ERP alone."""

        def apply() -> dict[str, Any]:
            customer = require("customers", body.customer_id)
            price_list = (
                require("price_lists", body.price_list_id)
                if body.price_list_id
                else None
            )
            period_id = body.period or "DEFAULT"
            period = store.tables["periods"].get(period_id)

            order_id = store.next_id("SO")
            lines: list[dict[str, Any]] = []
            status, reason = "POSTED", None

            for line in body.lines:
                item = store.tables["items"].get(line.item_id)
                if item is None:
                    status, reason = "REJECTED", f"item_not_found:{line.item_id}"
                    break
                if not item["active"]:
                    status, reason = "REJECTED", f"item_inactive:{line.item_id}"
                    break
                unit_price = resolve_price(price_list, body.customer_id, item)
                lines.append(
                    {
                        "item_id": item["id"],
                        "qty": line.qty,
                        # Snapshot the price. A later price change must not move
                        # the value of an order already on the books.
                        "unit_price": unit_price,
                        "amount": round(unit_price * line.qty, 2),
                    }
                )

            total = round(sum(line["amount"] for line in lines), 2)

            if status == "POSTED" and period is not None and period["status"] == "CLOSED":
                status, reason = "REJECTED", f"period_closed:{period_id}"
            if status == "POSTED" and not customer["active"]:
                status, reason = "REJECTED", "customer_inactive"
            if status == "POSTED" and total > float(customer["credit_limit"]):
                status, reason = "REJECTED", "credit_limit_exceeded"
            if status == "POSTED":
                rule = next(
                    (
                        candidate
                        for candidate in sorted(
                            store.tables["approval_rules"].values(),
                            key=lambda r: r["threshold"],
                        )
                        if candidate["active"] and total >= float(candidate["threshold"])
                    ),
                    None,
                )
                if rule is not None:
                    status = "HELD"
                    reason = f"approval_required:{rule['id']}"

            order = {
                "id": order_id,
                "customer_id": body.customer_id,
                "price_list_id": body.price_list_id,
                "period": period_id,
                "lines": lines,
                "total": total,
                "status": status,
                "reason": reason,
                "gl_posting_id": None,
                "created_at": now_iso(),
            }

            if status == "POSTED":
                posting_id = store.next_id("GL")
                store.tables["gl_postings"][posting_id] = {
                    "id": posting_id,
                    "order_id": order_id,
                    "customer_id": body.customer_id,
                    "amount": total,
                    "debit": AR_ACCOUNT,
                    "credit": REVENUE_ACCOUNT,
                    "period": period_id,
                    "posted_at": now_iso(),
                }
                order["gl_posting_id"] = posting_id

            store.tables["orders"][order_id] = order
            return {
                "body": order,
                "entity": "orders",
                "entity_id": order_id,
                "before": None,
                "after": order,
            }

        return commit(response, key, "order.create", body.model_dump(), apply)

    # ---------------------------------------------------------------- the UI

    # Both access paths call these same callables, so a parity difference can
    # only come from the access path -- never from a second copy of the rules.
    # Each adapter takes (args, idempotency_key) and returns the written row,
    # tagged with its table so the UI knows where to redirect.
    def adapter(fn, model, path_params: tuple[str, ...], table: str):
        def call(args: dict[str, Any], key: str) -> dict[str, Any]:
            payload = dict(args)
            positional = [payload.pop(name) for name in path_params]
            response = Response()
            if model is None:
                result = fn(*positional, response, key)
            else:
                result = fn(*positional, model(**payload), response, key)
            return {**result, "_table": table}

        return call

    operations: dict[str, Any] = {
        "create_customer": adapter(create_customer, CustomerIn, (), "customers"),
        "create_item": adapter(create_item, ItemIn, (), "items"),
        "update_item": adapter(patch_item, ItemPatch, ("item_id",), "items"),
        "create_price_list": adapter(create_price_list, PriceListIn, (), "price_lists"),
        "add_price_entry": adapter(
            add_price_entry, PriceEntryIn, ("list_id",), "price_lists"
        ),
        "add_price_override": adapter(
            add_price_override, PriceOverrideIn, ("list_id",), "price_lists"
        ),
        "create_approval_rule": adapter(
            create_approval_rule, ApprovalRuleIn, (), "approval_rules"
        ),
        "create_period": adapter(create_period, PeriodIn, (), "periods"),
        "close_period": adapter(close_period, None, ("period_id",), "periods"),
        "create_order": adapter(create_order, OrderIn, (), "orders"),
    }
    assert set(operations) == OPERATIONS, "the UI and the API disagree on the op list"

    register_ui(app, store, operations)
    return app


app = create_app()

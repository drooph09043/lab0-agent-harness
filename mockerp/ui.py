"""A plain HTML UI over the same ERP state.

This exists so the harness can be pointed at a system that has no usable API --
which is the normal case in enterprise configuration, and the reason ABAP, X++
and browser automation sit in the same job posting as REST.

Two things make it a fair test rather than a prop:

* The UI handlers call the *same* operation functions as the REST routes. There
  is one implementation of the business logic, so a parity difference can only
  come from the access path, never from a second copy of the rules.
* It is deliberately awkward in the ways real ERP screens are awkward: no
  headers to set, so idempotency has to travel in a visible form field; order
  lines are a fixed-row grid; and list pages render everything as text, so a
  reader has to put the types back.

Unstyled on purpose. The brief cut styled UI, and a convincing demo here is one
that looks like an ERP screen from 2004.

The form contract is published through ``/describe`` as ``ui_forms``, so the UI
connector discovers which fields exist instead of hardcoding them.
"""

from __future__ import annotations

import html
from typing import Any, Callable

from fastapi import Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .store import TABLES

# The field each form carries to hold the idempotency key. Named after the
# reference fields real ERPs expose (SAP's document reference, NetSuite's
# externalId) because that is exactly what it is standing in for.
REF_FIELD = "external_ref"

PAYMENT_TERMS = ["NET15", "NET30", "NET45", "NET60", "PREPAID"]
TAX_CLASSES = ["STANDARD", "REDUCED", "EXEMPT"]
ORDER_LINE_ROWS = 5

# op -> how to render it and how to read it back. Published via /describe.
FORM_SPECS: dict[str, dict[str, Any]] = {
    "create_customer": {
        "title": "Create customer",
        "path_params": [],
        "fields": [
            {"name": "id", "kind": "text", "required": True},
            {"name": "name", "kind": "text", "required": True},
            {"name": "credit_limit", "kind": "number", "required": True},
            {"name": "payment_terms", "kind": "select", "options": PAYMENT_TERMS},
            {"name": "active", "kind": "bool", "default": True},
        ],
    },
    "create_item": {
        "title": "Create item",
        "path_params": [],
        "fields": [
            {"name": "id", "kind": "text", "required": True},
            {"name": "name", "kind": "text", "required": True},
            {"name": "tax_class", "kind": "select", "options": TAX_CLASSES},
            {"name": "base_price", "kind": "number", "required": True},
            {"name": "active", "kind": "bool", "default": True},
        ],
    },
    "update_item": {
        "title": "Change item",
        "path_params": ["item_id"],
        "fields": [
            {"name": "item_id", "kind": "text", "required": True},
            {"name": "name", "kind": "text"},
            {"name": "tax_class", "kind": "select", "options": [""] + TAX_CLASSES},
            {"name": "base_price", "kind": "number"},
            # Tri-state: blank leaves the flag alone, which is how a partial
            # update has to be expressed on a screen with no PATCH verb.
            {"name": "active", "kind": "select", "options": ["", "true", "false"]},
        ],
    },
    "create_price_list": {
        "title": "Create price list",
        "path_params": [],
        "fields": [
            {"name": "id", "kind": "text", "required": True},
            {"name": "name", "kind": "text", "required": True},
            {"name": "currency", "kind": "text", "default": "INR"},
        ],
    },
    "add_price_entry": {
        "title": "Add price list entry",
        "path_params": ["list_id"],
        "fields": [
            {"name": "list_id", "kind": "text", "required": True},
            {"name": "item_id", "kind": "text", "required": True},
            {"name": "price", "kind": "number", "required": True},
        ],
    },
    "add_price_override": {
        "title": "Add customer price override",
        "path_params": ["list_id"],
        "fields": [
            {"name": "list_id", "kind": "text", "required": True},
            {"name": "customer_id", "kind": "text", "required": True},
            {"name": "item_id", "kind": "text", "required": True},
            {"name": "price", "kind": "number", "required": True},
        ],
    },
    "create_approval_rule": {
        "title": "Create approval rule",
        "path_params": [],
        "fields": [
            {"name": "id", "kind": "text", "required": True},
            {"name": "name", "kind": "text", "required": True},
            {"name": "threshold", "kind": "number", "required": True},
            {"name": "route_to", "kind": "text", "required": True},
            {"name": "active", "kind": "bool", "default": True},
        ],
    },
    "create_period": {
        "title": "Create period",
        "path_params": [],
        "fields": [
            {"name": "id", "kind": "text", "required": True},
            {"name": "status", "kind": "select", "options": ["OPEN", "CLOSED"]},
        ],
    },
    "close_period": {
        "title": "Close period",
        "path_params": ["period_id"],
        "destructive": True,
        "fields": [{"name": "period_id", "kind": "text", "required": True}],
    },
    "create_order": {
        "title": "Create sales order",
        "path_params": [],
        "fields": [
            {"name": "customer_id", "kind": "text", "required": True},
            {"name": "price_list_id", "kind": "text"},
            {"name": "period", "kind": "text"},
            {
                "name": "lines",
                "kind": "grid",
                "rows": ORDER_LINE_ROWS,
                "columns": ["item_id", "qty"],
            },
        ],
    },
}


# ------------------------------------------------------------------- rendering


def esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def cell(value: Any) -> str:
    """Render a value as the flat text an ERP list screen would show.

    Nested structures collapse to ``key=value; key=value``, which is lossy in
    exactly the way a real screen is lossy -- and is why the UI connector has to
    put the types back when it reads.
    """
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, dict):
        return "; ".join(f"{k}={cell(v)}" for k, v in value.items())
    if isinstance(value, list):
        return " | ".join(cell(v) for v in value)
    return str(value)


def page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(
        "<!doctype html>\n"
        f"<html><head><title>{esc(title)} - mockerp</title>"
        "<style>body{font-family:monospace;margin:1.5rem;max-width:70rem}"
        "table{border-collapse:collapse;margin:1rem 0}"
        "td,th{border:1px solid #999;padding:.2rem .5rem;text-align:left}"
        "label{display:block;margin:.4rem 0}"
        ".err{color:#a00;border:1px solid #a00;padding:.5rem}"
        "nav a{margin-right:.75rem}</style></head><body>"
        f"<nav><a href='/ui'>home</a>"
        + "".join(f"<a href='/ui/{t}'>{t}</a>" for t in TABLES)
        + "</nav>"
        f"<h1>{esc(title)}</h1>{body}</body></html>"
    )


def render_field(field: dict[str, Any]) -> str:
    name = field["name"]
    kind = field["kind"]
    default = field.get("default")

    if kind == "select":
        options = "".join(
            f"<option value='{esc(o)}'"
            + (" selected" if o == default else "")
            + f">{esc(o) or '(unchanged)'}</option>"
            for o in field["options"]
        )
        return f"<label>{esc(name)} <select name='{esc(name)}'>{options}</select></label>"

    if kind == "bool":
        checked = " checked" if default else ""
        return (
            f"<label>{esc(name)} "
            f"<input type='checkbox' name='{esc(name)}' value='true'{checked}></label>"
        )

    if kind == "grid":
        rows = "".join(
            "<tr>"
            + "".join(
                f"<td><input name='{esc(name)}_{col}_{index}' size='14'></td>"
                for col in field["columns"]
            )
            + "</tr>"
            for index in range(field["rows"])
        )
        head = "".join(f"<th>{esc(col)}</th>" for col in field["columns"])
        return f"<fieldset><legend>{esc(name)}</legend><table><tr>{head}</tr>{rows}</table></fieldset>"

    input_type = "number" if kind == "number" else "text"
    step = " step='any'" if kind == "number" else ""
    value = f" value='{esc(default)}'" if default is not None else ""
    return (
        f"<label>{esc(name)} "
        f"<input type='{input_type}'{step} name='{esc(name)}'{value}></label>"
    )


def render_form(op: str, spec: dict[str, Any], error: str | None = None) -> HTMLResponse:
    fields = "".join(render_field(field) for field in spec["fields"])
    warning = (
        "<p class='err'>This operation cannot be undone.</p>"
        if spec.get("destructive")
        else ""
    )
    return page(
        spec["title"],
        (f"<p class='err'>{esc(error)}</p>" if error else "")
        + warning
        + f"<form method='post' action='/ui/forms/{esc(op)}' id='form-{esc(op)}'>"
        + fields
        # The idempotency key travels as a visible reference field because a
        # browser cannot set a header. This is the whole trick of the UI path.
        + f"<label>{REF_FIELD} <input type='text' name='{REF_FIELD}' size='30'></label>"
        + f"<button type='submit' id='submit-{esc(op)}'>{esc(spec['title'])}</button>"
        + "</form>",
    )


# --------------------------------------------------------------------- parsing


def parse_number(raw: str) -> float | int:
    value = float(raw)
    return int(value) if value.is_integer() else value


def form_to_args(spec: dict[str, Any], form: dict[str, str]) -> dict[str, Any]:
    """Turn submitted strings back into the types the operation expects."""
    args: dict[str, Any] = {}
    for field in spec["fields"]:
        name, kind = field["name"], field["kind"]

        if kind == "grid":
            lines = []
            for index in range(field["rows"]):
                values = {
                    col: (form.get(f"{name}_{col}_{index}") or "").strip()
                    for col in field["columns"]
                }
                if not any(values.values()):
                    continue  # a blank grid row is not a line
                lines.append({"item_id": values["item_id"], "qty": int(values["qty"])})
            args[name] = lines
            continue

        raw = form.get(name)
        if kind == "bool":
            args[name] = raw is not None
            continue
        if raw is None or raw == "":
            # Blank means "leave it alone", so the key is omitted rather than
            # sent as null -- otherwise every partial update would blank fields.
            continue
        if kind == "number":
            args[name] = parse_number(raw)
        else:
            args[name] = raw
    return args


# ---------------------------------------------------------------------- routes


def register_ui(app: Any, store: Any, operations: dict[str, Callable]) -> None:
    """Mount the HTML UI, delegating to the same operation callables as REST."""

    @app.get("/ui", response_class=HTMLResponse)
    def ui_index() -> HTMLResponse:
        forms = "".join(
            f"<li><a href='/ui/forms/{op}' id='link-{op}'>{esc(spec['title'])}</a>"
            + (" <strong>(no undo)</strong>" if spec.get("destructive") else "")
            + "</li>"
            for op, spec in FORM_SPECS.items()
        )
        tables = "".join(f"<li><a href='/ui/{t}'>{t}</a></li>" for t in TABLES)
        return page(
            "mockerp",
            f"<h2>Configuration</h2><ul>{forms}</ul><h2>Data</h2><ul>{tables}</ul>",
        )

    @app.get("/ui/forms/{op}", response_class=HTMLResponse)
    def ui_form(op: str) -> HTMLResponse:
        spec = FORM_SPECS.get(op)
        if spec is None:
            raise HTTPException(404, f"no form for {op!r}")
        return render_form(op, spec)

    @app.post("/ui/forms/{op}")
    async def ui_submit(op: str, request: Request):
        spec = FORM_SPECS.get(op)
        if spec is None:
            raise HTTPException(404, f"no form for {op!r}")

        form = {key: str(value) for key, value in (await request.form()).items()}
        key = (form.get(REF_FIELD) or "").strip()
        if not key:
            # The UI mirrors the API rule rather than being the soft way in: a
            # configuration change with no reference cannot be deduplicated.
            return render_form(op, spec, error=f"{REF_FIELD} is required")

        try:
            args = form_to_args(spec, form)
        except ValueError as exc:
            return render_form(op, spec, error=f"could not read the form: {exc}")

        try:
            result = operations[op](args, key)
        except HTTPException as exc:
            return render_form(op, spec, error=f"{exc.status_code}: {exc.detail}")

        entity = result.get("id") or args.get(spec["path_params"][0] if spec["path_params"] else "id")
        table = result.get("_table", "")
        target = f"/ui/{table}/{entity}" if table and entity else "/ui"
        return RedirectResponse(target, status_code=303)

    @app.get("/ui/{table}", response_class=HTMLResponse)
    def ui_list(table: str) -> HTMLResponse:
        if table not in store.tables:
            raise HTTPException(404, f"unknown table {table!r}")
        rows = list(store.tables[table].values())
        if not rows:
            return page(table, "<p id='empty'>No records.</p>")

        columns = list(rows[0].keys())
        head = "".join(f"<th>{esc(col)}</th>" for col in columns)
        body = "".join(
            "<tr>"
            + "".join(f"<td data-field='{esc(col)}'>{esc(cell(row.get(col)))}</td>" for col in columns)
            + "</tr>"
            for row in rows
        )
        return page(
            table,
            f"<table id='rows-{esc(table)}'><tr>{head}</tr>{body}</table>"
            f"<p id='count'>{len(rows)} record(s)</p>",
        )

    @app.get("/ui/{table}/{entity_id}", response_class=HTMLResponse)
    def ui_detail(table: str, entity_id: str) -> HTMLResponse:
        if table not in store.tables:
            raise HTTPException(404, f"unknown table {table!r}")
        row = store.tables[table].get(entity_id)
        if row is None:
            raise HTTPException(404, f"{table}/{entity_id} not found")
        rows = "".join(
            f"<tr><th>{esc(key)}</th>"
            f"<td data-field='{esc(key)}'>{esc(cell(value))}</td></tr>"
            for key, value in row.items()
        )
        return page(f"{table} {entity_id}", f"<table id='detail'>{rows}</table>")

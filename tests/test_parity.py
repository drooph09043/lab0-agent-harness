"""Connector parity: same tasks, different access path, identical final state.

This is the architectural claim. The runtime is handed a REST client or a
Chromium browser and never learns which; if the final ERP state differs between
them, the abstraction is decoration.

Two independent ERPs are used, because running both connectors against one
target would grade the second run against state the first one created.
"""

from __future__ import annotations

from typing import Any

import pytest

from harness.connectors.api import ApiConnector
from harness.connectors.ui import UiConnector
from harness.evals.graders import audit_invariants, grade_task
from harness.evals.tasks import load_tasks
from harness.journal import Journal
from harness.runtime import Runtime
from mockerp.store import TABLES

pytest.importorskip("playwright", reason="the UI connector needs playwright")

# Set per row, so they cannot match across two separate runs and say nothing
# about whether the configuration landed the same way.
VOLATILE = {"created_at", "posted_at", "closed_at", "ts"}


def normalise(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: normalise(v) for k, v in sorted(value.items()) if k not in VOLATILE}
    if isinstance(value, list):
        return [normalise(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)  # 1000.0 from JSON and 1000 from a form field
    return value


def full_state(connector: Any) -> dict[str, Any]:
    return {table: normalise(connector.read(table)) for table in TABLES}


def run_suite(connector: Any, tmp_path, label: str) -> dict[str, Any]:
    """Run every task through one connector and return its final ERP state."""
    tasks = load_tasks()
    journal = Journal(str(tmp_path / f"{label}.jsonl"))
    outcome = Runtime(connector, journal, f"parity-{label}").execute(tasks)
    assert outcome.status == "completed", f"{label}: {outcome.status}"

    for task in tasks:
        results = grade_task(connector, task)
        failed = [r for r in results if not r.passed]
        assert not failed, f"{label}/{task.id}: {[r.detail for r in failed]}"

    invariants = audit_invariants(connector.audit())
    assert all(i.passed for i in invariants), [i.detail for i in invariants if not i.passed]

    return full_state(connector)


def test_api_and_ui_connectors_produce_identical_state(erp_pair, tmp_path):
    api_erp, ui_erp = erp_pair

    api = ApiConnector(api_erp["url"])
    try:
        api_state = run_suite(api, tmp_path, "api")
    finally:
        api.close()

    with UiConnector(ui_erp["url"]) as ui:
        ui_state = run_suite(ui, tmp_path, "ui")

    assert set(api_state) == set(ui_state)
    for table in sorted(api_state):
        assert api_state[table] == ui_state[table], (
            f"{table} differs between the REST and browser paths"
        )


def test_the_ui_path_enforces_the_same_idempotency_rule(erp, tmp_path):
    """A browser cannot send a header, so the key rides in a reference field.

    The rule still has to bite: a repeat under the same reference must be a
    lookup, not a second submit.
    """
    with UiConnector(erp["url"]) as ui:
        ui.describe()
        args = {
            "id": "CUST-X",
            "name": "Repeat Co",
            "credit_limit": 100000,
            "payment_terms": "NET30",
            "active": True,
        }
        first = ui.apply("create_customer", args, "ref-1")
        assert first["replayed"] is False

        for _ in range(3):
            again = ui.apply("create_customer", args, "ref-1")
            assert again["replayed"] is True
            assert again["result"] == first["result"]

        assert len(ui.read("customers")) == 1
        writes = [e for e in ui.audit() if not e.get("replayed")]
        assert len([w for w in writes if w["action"] == "customer.create"]) == 1


def test_a_ui_rejection_surfaces_as_an_operation_error(erp):
    """An ERP refusal must not look like success just because a page loaded."""
    from harness.connectors.base import OperationError

    with UiConnector(erp["url"]) as ui:
        ui.describe()
        with pytest.raises(OperationError) as caught:
            ui.apply("add_price_entry", {"list_id": "NOPE", "item_id": "X", "price": 1}, "r")
        assert "rejected on screen" in str(caught.value)


def test_the_screen_shows_what_the_api_reports(erp):
    """The UI is a real view of the same state, not a parallel store."""
    with UiConnector(erp["url"]) as ui:
        ui.describe()
        ui.apply(
            "create_item",
            {
                "id": "ITEM-S",
                "name": "Shown",
                "tax_class": "REDUCED",
                "base_price": 1500,
                "active": False,
            },
            "ref-screen",
        )
        scraped = ui.read_via_ui("items")
        assert len(scraped) == 1
        row = scraped[0]
        api_row = ui.read("items", "ITEM-S")

        assert row["id"] == api_row["id"] == "ITEM-S"
        assert row["tax_class"] == api_row["tax_class"] == "REDUCED"
        # The screen renders flat text, so types come back as strings. That is
        # the lossiness a UI connector has to cope with, not a bug.
        assert float(row["base_price"]) == api_row["base_price"] == 1500
        assert row["active"] == "false" and api_row["active"] is False


def test_the_connectors_are_interchangeable_to_the_runtime(erp_pair):
    """Both satisfy the same protocol, including the key-taking apply()."""
    from harness.connectors.base import Connector

    api_erp, ui_erp = erp_pair
    api = ApiConnector(api_erp["url"])
    try:
        with UiConnector(ui_erp["url"]) as ui:
            for connector in (api, ui):
                assert isinstance(connector, Connector)
                described = connector.describe()
                assert described["system"] == "mockerp"
                assert set(described["operations"]) == set(
                    api.describe()["operations"]
                )
    finally:
        api.close()

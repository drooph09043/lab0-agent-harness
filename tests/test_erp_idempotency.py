"""The ERP's side of the contract.

If these fail, no amount of care in the runtime makes retry safe -- dedupe has
to be enforced where the state actually lives.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from mockerp.app import create_app

CUSTOMER = {
    "id": "C1",
    "name": "Acme",
    "credit_limit": 100000,
    "payment_terms": "NET30",
}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(str(tmp_path / "erp"))) as test_client:
        yield test_client


def test_mutation_without_an_idempotency_key_is_refused(client):
    response = client.post("/customers", json=CUSTOMER)
    assert response.status_code == 428
    assert client.get("/entities/customers").json()["rows"] == []


def test_same_key_and_payload_applies_once_and_then_replays(client):
    first = client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "k1"})
    assert first.status_code == 201
    assert first.headers["X-Idempotent-Replay"] == "false"

    for _ in range(3):
        again = client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "k1"})
        assert again.status_code == 201
        assert again.headers["X-Idempotent-Replay"] == "true"
        assert again.json() == first.json()

    assert len(client.get("/entities/customers").json()["rows"]) == 1
    writes = [e for e in client.get("/audit").json()["entries"] if not e["replayed"]]
    assert len(writes) == 1


def test_same_key_with_a_different_payload_is_a_conflict(client):
    client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "k1"})
    changed = {**CUSTOMER, "credit_limit": 999999}
    response = client.post("/customers", json=changed, headers={"Idempotency-Key": "k1"})
    assert response.status_code == 409
    # The original value stands; a key collision must never silently overwrite.
    assert client.get("/entities/customers/C1").json()["credit_limit"] == 100000


def test_replayed_order_does_not_post_to_the_gl_twice(client):
    client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "c"})
    client.post(
        "/items",
        json={"id": "I1", "name": "Widget", "tax_class": "STANDARD", "base_price": 100},
        headers={"Idempotency-Key": "i"},
    )
    order = {"customer_id": "C1", "lines": [{"item_id": "I1", "qty": 5}]}

    first = client.post("/orders", json=order, headers={"Idempotency-Key": "o1"})
    assert first.json()["status"] == "POSTED"
    posting_id = first.json()["gl_posting_id"]

    for _ in range(5):
        replay = client.post("/orders", json=order, headers={"Idempotency-Key": "o1"})
        assert replay.json()["gl_posting_id"] == posting_id

    postings = client.get("/entities/gl_postings").json()["rows"]
    assert len(postings) == 1
    assert postings[0]["amount"] == 500


def test_audit_log_is_append_only_across_a_restart(tmp_path):
    data_dir = str(tmp_path / "erp")
    with TestClient(create_app(data_dir)) as first:
        first.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "k1"})
        before = first.get("/audit").json()["entries"]

    # A fresh process over the same directory: history is kept, not restarted.
    with TestClient(create_app(data_dir)) as second:
        second.post(
            "/items",
            json={"id": "I1", "name": "W", "tax_class": "EXEMPT", "base_price": 1},
            headers={"Idempotency-Key": "k2"},
        )
        after = second.get("/audit").json()["entries"]
        # The replay cache survived too, so a retry across a restart is safe.
        assert (
            second.post(
                "/customers", json=CUSTOMER, headers={"Idempotency-Key": "k1"}
            ).headers["X-Idempotent-Replay"]
            == "true"
        )

    assert after[: len(before)] == before
    assert [e["seq"] for e in after] == sorted(e["seq"] for e in after)


def test_order_rejections_are_state_rather_than_http_errors(client):
    client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "c"})
    client.post(
        "/items",
        json={
            "id": "I1",
            "name": "Widget",
            "tax_class": "STANDARD",
            "base_price": 100,
            "active": False,
        },
        headers={"Idempotency-Key": "i"},
    )
    response = client.post(
        "/orders",
        json={"customer_id": "C1", "lines": [{"item_id": "I1", "qty": 1}]},
        headers={"Idempotency-Key": "o"},
    )
    assert response.status_code == 201
    assert response.json()["status"] == "REJECTED"
    assert response.json()["reason"] == "item_inactive:I1"
    assert client.get("/entities/gl_postings").json()["rows"] == []


def test_credit_limit_and_closed_period_block_a_posting(client):
    client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "c"})
    client.post(
        "/items",
        json={"id": "I1", "name": "W", "tax_class": "STANDARD", "base_price": 1000},
        headers={"Idempotency-Key": "i"},
    )
    over = client.post(
        "/orders",
        json={"customer_id": "C1", "lines": [{"item_id": "I1", "qty": 500}]},
        headers={"Idempotency-Key": "o1"},
    ).json()
    assert over["status"] == "REJECTED"
    assert over["reason"] == "credit_limit_exceeded"

    client.post("/periods", json={"id": "P1"}, headers={"Idempotency-Key": "p"})
    client.post("/periods/P1/close", headers={"Idempotency-Key": "pc"})
    backdated = client.post(
        "/orders",
        json={"customer_id": "C1", "period": "P1", "lines": [{"item_id": "I1", "qty": 1}]},
        headers={"Idempotency-Key": "o2"},
    ).json()
    assert backdated["status"] == "REJECTED"
    assert backdated["reason"] == "period_closed:P1"
    assert client.get("/entities/gl_postings").json()["rows"] == []


def test_order_price_is_snapshotted_at_posting_time(client):
    client.post("/customers", json=CUSTOMER, headers={"Idempotency-Key": "c"})
    client.post(
        "/items",
        json={"id": "I1", "name": "W", "tax_class": "STANDARD", "base_price": 100},
        headers={"Idempotency-Key": "i"},
    )
    order = client.post(
        "/orders",
        json={"customer_id": "C1", "lines": [{"item_id": "I1", "qty": 2}]},
        headers={"Idempotency-Key": "o"},
    ).json()
    assert order["total"] == 200

    client.patch("/items/I1", json={"base_price": 900}, headers={"Idempotency-Key": "u"})
    assert client.get(f"/entities/orders/{order['id']}").json()["total"] == 200
    assert client.get(f"/entities/gl_postings/{order['gl_posting_id']}").json()["amount"] == 200

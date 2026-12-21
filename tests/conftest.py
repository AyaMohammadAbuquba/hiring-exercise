"""Shared set-up for the tests.

Tests never touch the files in data/: each one gets an empty database, and the
provider's sandbox is emptied and kept in memory.
"""

import os
import sys
import tempfile

if sys.version_info[:2] != (3, 12):
    raise SystemExit("This exercise needs Python 3.12. You are running Python %d.%d. "
                     'See "Get it running" in README.md.' % sys.version_info[:2])

_scratch = tempfile.mkdtemp(prefix="order-service-tests-")
os.environ["ORDERS_DB"] = os.path.join(_scratch, "orders.db")
os.environ["SERVICE_LOG"] = os.path.join(_scratch, "service.log")
os.environ["PROVIDER_STATE"] = os.path.join(_scratch, "provider-state.json")

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import provider  # noqa: E402
from app import db, provider_client  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture
def client(tmp_path, monkeypatch):
    """The API, on an empty database, with an empty well-behaved provider."""
    monkeypatch.setenv("ORDERS_DB", str(tmp_path / "orders.db"))
    monkeypatch.setenv("SERVICE_LOG", str(tmp_path / "service.log"))
    db.init()
    provider.reset()
    provider_client.reset_wait()  # a "please wait" from one test must not leak into the next
    return TestClient(app)


def place(client, items, customer_id="cust-1", request_id="req-1"):
    """POST /orders with a cart given as {"KETTLE": 1, ...}."""
    cart = [{"sku": sku, "quantity": quantity} for sku, quantity in items.items()]
    return client.post("/orders", json={"customer_id": customer_id, "request_id": request_id, "items": cart})

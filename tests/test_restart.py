"""The purchase -> provider reference link survives a restart of the service.

Each step runs in a fresh Python process on the same database and provider
state file, which is what a restart is. Nothing here touches data/.
"""

import json
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

STEP = r"""
import json, sys
import provider
from fastapi.testclient import TestClient
from app import provider_client, pricing
from app.main import app

action, plan = sys.argv[1], json.loads(sys.argv[2])
if plan:
    provider.set_plan([tuple(step) if isinstance(step, list) else step for step in plan])
cart = [{"sku": "KETTLE", "quantity": 1}]
if action == "buy":
    reply = TestClient(app).post("/orders", json={"customer_id": "cust-r", "request_id": "req-r", "items": cart})
    print(json.dumps({"status": reply.status_code, "body": reply.json()}))
elif action == "crash_after_provider":
    # The provider creates and bills the order, then we die before storing it.
    order = provider_client.place_order("cust-r", "req-r", pricing.price_cart(cart))
    print(json.dumps({"provider_order": order["id"]}))
elif action == "provider_orders":
    print(json.dumps(provider.list_orders("cust-r").body["orders"]))
"""


@pytest.fixture
def restart(tmp_path):
    env = dict(os.environ)
    env.update(ORDERS_DB=str(tmp_path / "orders.db"), PROVIDER_STATE=str(tmp_path / "provider-state.json"),
               SERVICE_LOG=str(tmp_path / "service.log"))
    env.pop("PROVIDER_SEED", None)

    def run(action, plan=()):
        done = subprocess.run([sys.executable, "-c", STEP, action, json.dumps(list(plan))],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout.strip().splitlines()[-1])
    return run


def live_and_billed(orders):
    return [o for o in orders if o["status"] == "live"], sum(o["amount_cents"] for o in orders)


def test_503_then_restart_then_buy_again_bills_once(restart):
    assert restart("buy", ["timeout"] * 3)["status"] == 503
    second = restart("buy")
    assert second["status"] == 201
    third = restart("buy")
    assert third["status"] == 200
    assert third["body"]["order_id"] == second["body"]["order_id"]

    orders = restart("provider_orders")
    live, billed = live_and_billed(orders)
    assert [o["id"] for o in live] == [second["body"]["provider_order_id"]]
    assert billed == 1999
    # generation 0 was cancelled and refunded; generation 1 is the live one
    assert [o["reference"].rsplit("-", 1)[-1] if o["reference"].count("-") > 1 else "0" for o in orders] == ["0", "1"]
    assert [o["status"] for o in orders] == ["cancelled", "live"]
    assert orders[0]["amount_cents"] == 0


def test_two_failed_attempts_with_restarts_between_still_bill_once(restart):
    assert restart("buy", ["timeout"] * 3)["status"] == 503
    assert restart("buy", ["timeout"] * 3)["status"] == 503
    assert restart("buy")["status"] == 201
    assert restart("buy")["status"] == 200
    live, billed = live_and_billed(restart("provider_orders"))
    assert len(live) == 1
    assert billed == 1999


def test_crash_between_provider_and_database_is_picked_up_on_the_next_request(restart):
    made = restart("crash_after_provider")["provider_order"]
    again = restart("buy")
    assert again["status"] == 201
    assert again["body"]["provider_order_id"] == made  # adopted, not created again
    live, billed = live_and_billed(restart("provider_orders"))
    assert [o["id"] for o in live] == [made]
    assert billed == 1999

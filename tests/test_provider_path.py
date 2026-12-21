"""Talking to the provider: duplicate charges, stock holds, "please wait", one order per purchase."""

import sqlite3
import threading
import time

import provider
from app import config, db, orders
from tests.conftest import place


def live_orders(customer_id="cust-1"):
    return [o for o in provider.list_orders(customer_id).body["orders"] if o["status"] == "live"]


def billed(customer_id="cust-1"):
    """Cents the provider has taken from this customer, over all their orders."""
    return sum(o["amount_cents"] for o in provider.list_orders(customer_id).body["orders"])


# --- Charged twice / four times (complaints 1 and 2) ---------------------------------------

def test_a_timeout_then_success_bills_the_customer_once(client):
    # The timed-out call did create the order. The retry must not create a second one.
    provider.set_plan(["timeout", "ok"])
    response = place(client, {"KETTLE": 1, "TEA-BLACK": 2})
    assert response.status_code == 201
    order = response.json()
    assert len(provider.list_orders("cust-1").body["orders"]) == 1
    assert live_orders()[0]["id"] == order["provider_order_id"]
    assert billed() == 2759
    assert order["charged"] == order["total"] == 27.59


def test_two_timeouts_then_success_bills_once(client):
    provider.set_plan(["timeout", "timeout", "ok"])
    assert place(client, {"KETTLE": 1}).status_code == 201
    assert len(provider.list_orders("cust-1").body["orders"]) == 1
    assert billed() == 1999


def test_when_we_answer_503_nothing_stays_billed(client):
    # Complaint 2: "it said the order failed" but the customer was charged anyway.
    provider.set_plan(["timeout", "timeout", "timeout"])
    assert place(client, {"KETTLE": 1}).status_code == 503
    assert live_orders() == []
    assert billed() == 0
    assert provider.list_holds().body["holds"] == []


def test_buy_again_after_503_gives_one_order_and_one_charge(client):
    provider.set_plan(["timeout", "timeout", "timeout"])
    assert place(client, {"KETTLE": 1}).status_code == 503
    again = place(client, {"KETTLE": 1})  # the customer presses Buy again, same request
    assert again.status_code == 201
    assert len(live_orders()) == 1
    assert live_orders()[0]["id"] == again.json()["provider_order_id"]
    assert billed() == 1999
    assert len(client.get("/customers/cust-1").json()["orders"]) == 1


def test_a_repeated_request_does_not_call_the_provider_again(client):
    place(client, {"KETTLE": 1})
    calls_before = len(provider.calls())
    assert place(client, {"KETTLE": 1}).status_code == 200
    assert len(provider.calls()) == calls_before
    assert len(provider.list_orders("cust-1").body["orders"]) == 1


def test_an_order_the_provider_already_has_is_used_not_created_again(client):
    # e.g. the provider created it but we crashed before storing it
    first = place(client, {"KETTLE": 1}).json()
    connection = sqlite3.connect(config.orders_db())
    connection.execute("DELETE FROM order_lines")
    connection.execute("DELETE FROM orders")
    connection.commit()
    connection.close()
    again = place(client, {"KETTLE": 1})
    assert again.status_code == 201
    assert again.json()["provider_order_id"] == first["provider_order_id"]
    assert len(provider.list_orders("cust-1").body["orders"]) == 1


# --- Stock left on hold (complaint 5) -------------------------------------------------------

def test_out_of_stock_leaves_nothing_on_hold(client):
    provider.reset(stock={"GRINDER": 0})
    response = place(client, {"KETTLE": 2, "TEA-BLACK": 1, "GRINDER": 1})
    assert response.status_code == 409
    assert provider.list_holds().body["holds"] == []
    assert provider.stock("KETTLE") == 1000
    assert provider.stock("TEA-BLACK") == 1000
    assert provider.list_orders().body["orders"] == []


def test_refused_orders_do_not_use_up_stock_for_the_next_customer(client):
    provider.reset(stock={"GRINDER": 1, "KETTLE": 0})
    # Grinder is reserved first, then the kettle is missing: the grinder must come back.
    assert place(client, {"GRINDER": 1, "KETTLE": 1}, customer_id="a", request_id="1").status_code == 409
    assert place(client, {"GRINDER": 1}, customer_id="b", request_id="1").status_code == 201


def test_after_out_of_stock_the_same_request_can_succeed_later(client):
    provider.reset(stock={"GRINDER": 0})
    assert place(client, {"GRINDER": 1}).status_code == 409
    provider.reset()
    assert place(client, {"GRINDER": 1}).status_code == 201


# --- "Please wait" (complaint 6) ------------------------------------------------------------

def test_a_long_wait_answers_503_with_retry_after(client):
    provider.set_plan([("busy", 30)])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"


def test_retry_after_is_rounded_up_to_whole_seconds(client):
    provider.set_plan([("busy", 2.5)])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "3"


def test_during_a_long_wait_we_do_not_call_the_provider_at_all(client):
    provider.set_plan([("busy", 30)])
    place(client, {"KETTLE": 1}, request_id="a")
    calls = len(provider.calls())
    response = place(client, {"TEAPOT": 1}, customer_id="cust-2", request_id="b")  # someone else, right after
    assert response.status_code == 503
    assert 1 <= int(response.headers["Retry-After"]) <= 30
    assert len(provider.calls()) == calls
    assert provider.early_calls() == 0


def test_a_short_wait_is_sat_out_and_the_order_goes_through(client):
    provider.set_plan([("busy", 1.5), "ok"])
    started = time.monotonic()
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 201
    assert time.monotonic() - started >= 1.5
    assert provider.early_calls() == 0
    assert len(provider.list_orders().body["orders"]) == 1


def test_a_long_wait_after_a_timeout_leaves_nothing_billed(client):
    provider.set_plan(["timeout", ("busy", 30)])
    assert place(client, {"KETTLE": 1}).status_code == 503
    assert live_orders() == []
    assert billed() == 0


def test_giving_up_never_cancels_an_order_a_parallel_request_stores(client, monkeypatch):
    # Request A times out 3 times and is about to cancel what the provider made.
    # Request B, the same purchase, arrives at that moment and would find A's live
    # provider order and store it as confirmed. Without the per-purchase lock, A then
    # cancels an order B has just confirmed.
    from app import provider_client
    stored = threading.Event()
    real_abandon, real_save = provider_client.abandon, db.save_order
    second = {}

    def save_and_signal(*args, **kwargs):
        order_id = real_save(*args, **kwargs)
        stored.set()
        return order_id

    def abandon_while_b_arrives(reference):
        thread = threading.Thread(target=lambda: second.update(response=place(client, {"KETTLE": 1})))
        second["thread"] = thread
        thread.start()
        stored.wait(0.5)  # give B the chance to store (it can only if nothing stops it)
        real_abandon(reference)

    monkeypatch.setattr(db, "save_order", save_and_signal)
    monkeypatch.setattr(provider_client, "abandon", abandon_while_b_arrives)
    provider.set_plan(["timeout", "timeout", "timeout"])
    first = place(client, {"KETTLE": 1})
    second["thread"].join()

    assert first.status_code == 503
    response = second["response"]
    assert response.status_code == 201
    stored_order = response.json()
    assert provider.get_order(stored_order["provider_order_id"]).body["order"]["status"] == "live"
    assert len(live_orders()) == 1
    assert billed() == 1999


# --- One purchase, one order --------------------------------------------------------------

def test_the_same_request_id_with_a_different_cart_is_refused(client):
    assert place(client, {"KETTLE": 1}).status_code == 201
    response = place(client, {"KETTLE": 2})
    assert response.status_code == 409
    assert place(client, {"TEAPOT": 1}).status_code == 409
    assert len(provider.list_orders().body["orders"]) == 1


def test_the_same_cart_written_differently_is_the_same_purchase(client):
    first = client.post("/orders", json={"customer_id": "c", "request_id": "r", "items": [
        {"sku": "TEA-BLACK", "quantity": 1}, {"sku": "KETTLE", "quantity": 1}, {"sku": "TEA-BLACK", "quantity": 2}]})
    second = client.post("/orders", json={"customer_id": "c", "request_id": "r", "items": [
        {"sku": "KETTLE", "quantity": 1}, {"sku": "TEA-BLACK", "quantity": 3}]})
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["order_id"] == first.json()["order_id"]


def test_identical_requests_at_the_same_moment_make_one_order(client):
    provider.set_plan(["slow"] * 8)  # widen the window
    results, errors = [], []
    start = threading.Barrier(8)

    def buy():
        try:
            start.wait()
            results.append(orders.create_order("cust-1", "same", [{"sku": "KETTLE", "quantity": 1}]))
        except Exception as error:  # noqa: BLE001
            errors.append(error)

    threads = [threading.Thread(target=buy) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert len({order["order_id"] for order, _ in results}) == 1
    assert sum(1 for _, created in results if created) == 1
    assert len(db.orders_of_customer("cust-1")) == 1
    assert len(provider.list_orders("cust-1").body["orders"]) == 1
    assert billed() == 1999


def test_the_database_refuses_a_second_confirmed_order_for_one_purchase(client):
    db.save_order("c", "r", "P-1", [], 1.0)
    try:
        db.save_order("c", "r", "P-2", [], 1.0)
        assert False, "a second confirmed order was stored"
    except db.DuplicatePurchase:
        pass


def test_the_service_starts_on_a_database_that_still_has_duplicates(client):
    connection = sqlite3.connect(config.orders_db())
    connection.execute("DROP INDEX one_confirmed_order_per_purchase")
    for provider_order in ("P-1", "P-2"):
        connection.execute("INSERT INTO orders (customer_id, request_id, status, provider_order_id, total, charged,"
                           " created_at) VALUES ('c', 'r', 'confirmed', ?, 1, 1, '2026-11-03T10:00:00Z')",
                           (provider_order,))
    connection.commit()
    connection.close()
    db.init()  # must not crash
    assert db.ensure_one_order_per_purchase() is False

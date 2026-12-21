"""Shop credit limit, the daily report, and the quantity limit after merging lines."""

import threading

import provider
from app import clock, db
from tests.conftest import place


def give(client, amount, customer_id="cust-7"):
    return client.post("/customers/%s/credit" % customer_id, json={"amount": amount, "note": "Sorry"})


def credit_of(client, customer_id="cust-7"):
    return client.get("/customers/%s" % customer_id).json()["credit"]


# --- Shop credit: never more than 25.00 per customer --------------------------------------

def test_exactly_25_in_one_grant_is_allowed(client):
    assert give(client, 25.00).json() == {"customer_id": "cust-7", "credit": 25.00}


def test_more_than_25_in_one_grant_is_refused(client):
    assert give(client, 25.01).status_code == 409
    assert credit_of(client) == 0


def test_grants_add_up_to_exactly_25(client):
    assert give(client, 10).status_code == 200
    assert give(client, 15).status_code == 200
    assert credit_of(client) == 25.00


def test_one_cent_above_the_limit_over_several_grants_is_refused(client):
    give(client, 10)
    give(client, 15)
    response = give(client, 0.01)
    assert response.status_code == 409
    assert credit_of(client) == 25.00  # the refused grant is not stored


def test_a_grant_that_would_cross_the_limit_is_refused_whole(client):
    give(client, 20)
    assert give(client, 5.01).status_code == 409
    assert credit_of(client) == 20.00
    assert give(client, 5.00).status_code == 200  # what fits is still allowed
    assert credit_of(client) == 25.00


def test_cents_that_add_up_to_25_are_not_refused_by_float_drift(client):
    # 10.1 + 10.2 + 4.7 in floats is 24.999999999999996 or 25.000000000000004; in cents it is 25.00
    for amount in (10.1, 10.2, 4.7):
        assert give(client, amount).status_code == 200
    assert credit_of(client) == 25.00
    assert give(client, 0.01).status_code == 409


def test_the_limit_is_per_customer(client):
    give(client, 25, customer_id="cust-7")
    assert give(client, 25, customer_id="cust-8").status_code == 200


def test_grants_at_the_same_moment_cannot_cross_the_limit(client):
    results = []
    start = threading.Barrier(10)

    def grant():
        start.wait()
        try:
            db.add_credit("cust-9", 5.00, "Sorry")
            results.append("ok")
        except db.CreditLimitExceeded:
            results.append("refused")

    threads = [threading.Thread(target=grant) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 5
    assert db.credit_balance("cust-9") == 25.00


# --- The daily report: confirmed orders only (complaint 7) ----------------------------------

def test_the_report_leaves_out_cancelled_orders(client):
    place(client, {"KETTLE": 1}, request_id="a")
    cancelled = place(client, {"GRINDER": 1, "SPOON": 3}, request_id="b").json()
    place(client, {"TEAPOT": 1, "KETTLE": 1}, request_id="c")
    client.post("/orders/%d/cancel" % cancelled["order_id"])
    report = client.get("/reports/daily").json()
    assert report == {
        "date": clock.today(),
        "orders": 2,
        "revenue": 61.58,  # 19.99 + 21.60 + 19.99
        "units_sold": {"KETTLE": 2, "TEAPOT": 1},
    }


def test_a_day_where_every_order_was_cancelled(client):
    order = place(client, {"KETTLE": 1}).json()
    client.post("/orders/%d/cancel" % order["order_id"])
    report = client.get("/reports/daily").json()
    assert report["orders"] == 0
    assert report["revenue"] == 0
    assert report["units_sold"] == {}


def test_revenue_adds_up_to_the_cent(client):
    # 10 orders of 0.10-ish amounts would drift in floats
    for n in range(10):
        place(client, {"TEA-GREEN": 1}, request_id="r%d" % n)  # 4.01 each
    assert client.get("/reports/daily").json()["revenue"] == 40.10


# --- 1,000 units per product, after lines for the same product are added up ------------------

def price(client, lines):
    return client.post("/price", json={"items": [{"sku": sku, "quantity": q} for sku, q in lines]})


def test_1000_of_one_product_is_allowed(client):
    assert price(client, [("SPOON", 1000)]).status_code == 200


def test_1001_in_one_line_is_refused(client):
    assert price(client, [("SPOON", 1001)]).status_code == 422


def test_two_lines_adding_up_to_1000_are_allowed(client):
    response = price(client, [("SPOON", 600), ("SPOON", 400)])
    assert response.status_code == 200
    assert response.json()["lines"][0]["quantity"] == 1000


def test_two_lines_adding_up_to_1001_are_refused(client):
    assert price(client, [("SPOON", 600), ("SPOON", 401)]).status_code == 422


def test_split_lines_cannot_bypass_the_limit_on_an_order(client):
    response = client.post("/orders", json={"customer_id": "c", "request_id": "r", "items": [
        {"sku": "KETTLE", "quantity": 1000}, {"sku": "KETTLE", "quantity": 1000}]})
    assert response.status_code == 422
    assert provider.calls() == []  # refused before anything is sent to the provider


def test_the_limit_is_per_product_not_per_cart(client):
    assert price(client, [("SPOON", 1000), ("KETTLE", 1000)]).status_code == 200

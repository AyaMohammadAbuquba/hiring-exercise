import provider
from tests.conftest import place


def test_an_order_is_created(client):
    response = place(client, {"TEAPOT": 1, "TEA-BLACK": 2})
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "confirmed"
    assert order["total"] == 29.20
    assert order["charged"] == 29.20
    assert [line["sku"] for line in order["lines"]] == ["TEAPOT", "TEA-BLACK"]


def test_the_provider_gets_the_order(client):
    order = place(client, {"TEAPOT": 1}).json()
    at_provider = provider.get_order(order["provider_order_id"]).body["order"]
    assert at_provider["items"] == [{"sku": "TEAPOT", "quantity": 1}]
    assert at_provider["amount_cents"] == 2160
    assert at_provider["status"] == "live"


def test_the_same_request_again_returns_the_same_order(client):
    first = place(client, {"GRINDER": 1})
    second = place(client, {"GRINDER": 1})
    assert second.status_code == 200
    assert second.json()["order_id"] == first.json()["order_id"]
    assert len(provider.list_orders().body["orders"]) == 1


def test_two_customers_can_use_the_same_request_id(client):
    first = place(client, {"GRINDER": 1}, customer_id="cust-1", request_id="abc")
    second = place(client, {"GRINDER": 1}, customer_id="cust-2", request_id="abc")
    assert second.status_code == 201
    assert second.json()["order_id"] != first.json()["order_id"]


def test_an_order_can_be_read_back(client):
    order = place(client, {"MUG-SMALL": 2}).json()
    assert client.get("/orders/%d" % order["order_id"]).json() == order


def test_an_order_that_does_not_exist(client):
    assert client.get("/orders/99999").status_code == 404


def test_out_of_stock(client):
    provider.reset(stock={"GRINDER": 1})
    response = place(client, {"GRINDER": 2})
    assert response.status_code == 409


def test_one_timeout_and_the_order_still_goes_through(client):
    provider.set_plan(["timeout", "ok"])
    response = place(client, {"KETTLE": 1})
    assert response.status_code == 201
    assert response.json()["status"] == "confirmed"


def test_the_provider_keeps_timing_out(client):
    provider.set_plan(["timeout", "timeout", "timeout"])
    assert place(client, {"KETTLE": 1}).status_code == 503


def test_a_short_wait_when_the_provider_is_busy(client):
    provider.set_plan([("busy", 0.01), "ok"])
    assert place(client, {"KETTLE": 1}).status_code == 201


def test_cancelling_an_order(client):
    order = place(client, {"GRINDER": 1}).json()
    assert provider.stock("GRINDER") == 999

    cancelled = client.post("/orders/%d/cancel" % order["order_id"]).json()
    assert cancelled["status"] == "cancelled"
    assert cancelled["charged"] == 0
    at_provider = provider.get_order(order["provider_order_id"]).body["order"]
    assert at_provider["status"] == "cancelled"
    assert at_provider["amount_cents"] == 0
    assert provider.stock("GRINDER") == 1000


def test_cancelling_twice_is_fine(client):
    order = place(client, {"GRINDER": 1}).json()
    client.post("/orders/%d/cancel" % order["order_id"])
    assert client.post("/orders/%d/cancel" % order["order_id"]).status_code == 200

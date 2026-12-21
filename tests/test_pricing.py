def price(client, items):
    cart = [{"sku": sku, "quantity": quantity} for sku, quantity in items.items()]
    response = client.post("/price", json={"items": cart})
    assert response.status_code == 200
    return response.json()


def test_a_single_item_costs_its_price(client):
    assert price(client, {"KETTLE": 1})["total"] == 19.99


def test_items_without_a_deal_add_up(client):
    assert price(client, {"KETTLE": 1, "TEA-BLACK": 2, "GRINDER": 1})["total"] == 62.49


def test_percent_off(client):
    assert price(client, {"TEAPOT": 1})["total"] == 21.60


def test_three_teaspoons_for_three(client):
    assert price(client, {"SPOON": 3})["total"] == 3.00


def test_a_fourth_teaspoon_costs_the_normal_price(client):
    assert price(client, {"SPOON": 4})["total"] == 4.20


def test_buy_two_mugs_get_the_cheapest_free(client):
    priced = price(client, {"MUG-LARGE": 2, "MUG-SMALL": 1})
    assert priced["total"] == 17.00


def test_two_mugs_are_not_enough_for_the_deal(client):
    assert price(client, {"MUG-LARGE": 1, "MUG-MEDIUM": 1})["total"] == 14.50


def test_the_total_is_the_sum_of_the_lines(client):
    priced = price(client, {"KETTLE": 1, "TEAPOT": 2, "SPOON": 5})
    assert priced["total"] == round(sum(line["line_total"] for line in priced["lines"]), 2)


def test_a_product_listed_twice_becomes_one_line(client):
    response = client.post("/price", json={"items": [{"sku": "TEA-BLACK", "quantity": 1},
                                                    {"sku": "TEA-BLACK", "quantity": 2}]})
    assert response.json()["lines"] == [
        {"sku": "TEA-BLACK", "quantity": 3, "unit_price": 3.80, "line_total": 11.40}
    ]


def test_an_unknown_product_is_refused(client):
    response = client.post("/price", json={"items": [{"sku": "SAMOVAR", "quantity": 1}]})
    assert response.status_code == 422


# --- Corrected pricing: whole cents, half up, per-unit percent off, the mug deal ------------
# Expected values worked out by hand from the README's price table.

def line_of(priced, sku):
    return next(line for line in priced["lines"] if line["sku"] == sku)


def test_green_tea_readme_example(client):
    assert price(client, {"TEA-GREEN": 1})["total"] == 4.01   # 4.45 less 10% = 4.005 -> 4.01
    assert price(client, {"TEA-GREEN": 3})["total"] == 12.03


def test_percent_off_is_per_unit_order_1017(client):
    # Complaint 3: four bags of coffee beans. 7.30 less 15% = 6.205 -> 6.21 each.
    assert price(client, {"COFFEE": 4})["total"] == 24.84


def test_half_a_cent_rounds_up(client):
    # Paper filters: 2.25 less 30% = 1.575 -> 1.58
    assert price(client, {"FILTERS": 1})["total"] == 1.58
    assert price(client, {"FILTERS": 3})["total"] == 4.74


def test_six_mugs_two_free_order_1111(client):
    # Complaint 4: six medium mugs, the two cheapest are free.
    assert price(client, {"MUG-MEDIUM": 6})["total"] == 24.00


def test_five_mugs_one_free(client):
    assert price(client, {"MUG-SMALL": 5})["total"] == 18.00


def test_nine_mugs_three_free(client):
    assert price(client, {"MUG-LARGE": 9})["total"] == 51.00


def test_free_mugs_are_the_cheapest_across_sizes(client):
    priced = price(client, {"MUG-LARGE": 4, "MUG-MEDIUM": 1, "MUG-SMALL": 1})
    # 6 mugs: 2 free, the small (4.50) and the medium (6.00)
    assert line_of(priced, "MUG-LARGE")["line_total"] == 34.00
    assert line_of(priced, "MUG-MEDIUM")["line_total"] == 0.00
    assert line_of(priced, "MUG-SMALL")["line_total"] == 0.00
    assert priced["total"] == 34.00


def test_free_mugs_can_come_from_two_sizes(client):
    priced = price(client, {"MUG-SMALL": 1, "MUG-MEDIUM": 5})
    # 6 mugs: 2 free, the small and one medium
    assert line_of(priced, "MUG-SMALL")["line_total"] == 0.00
    assert line_of(priced, "MUG-MEDIUM")["line_total"] == 24.00
    assert priced["total"] == 24.00


def test_mugs_and_other_deals_together(client):
    # 3 mugs (cheapest free) + 3 green tea + 4 spoons
    priced = price(client, {"MUG-LARGE": 2, "MUG-SMALL": 1, "TEA-GREEN": 3, "SPOON": 4})
    assert priced["total"] == 33.23  # 17.00 + 12.03 + 4.20
    assert all(round(line["line_total"], 2) == line["line_total"] for line in priced["lines"])


def test_many_teaspoons(client):
    assert price(client, {"SPOON": 7})["total"] == 7.20   # 2 sets of 3 for 3.00, plus 1.20


def test_a_kettle_is_billed_1999_cents_order_1267(client):
    # Complaint 3: int(19.99 * 100) is 1998. The provider must bill exactly our total.
    import provider
    from tests.conftest import place
    order = place(client, {"KETTLE": 1}).json()
    assert provider.get_order(order["provider_order_id"]).body["order"]["amount_cents"] == 1999
    assert order["charged"] == order["total"] == 19.99


def test_the_amount_sent_to_the_provider_is_the_exact_total(client):
    import provider
    from tests.conftest import place
    for n, cart in enumerate([{"COFFEE": 4}, {"FILTERS": 3}, {"MUG-MEDIUM": 6, "TEA-GREEN": 3}, {"KETTLE": 3}]):
        order = place(client, cart, request_id="r%d" % n).json()
        billed = provider.get_order(order["provider_order_id"]).body["order"]["amount_cents"]
        assert billed == round(order["total"] * 100)

"""Works out what a cart costs, applying the deals in catalog.py.

All arithmetic is done in Decimal and rounded to the cent with half-up rounding,
so a price is never off by a cent because of binary floating point. Amounts are
turned back into floats (like 19.99) only at the edge, for the API and the
database.
"""

from decimal import ROUND_HALF_UP, Decimal

from app.catalog import DEALS, PRODUCTS, find_deal

CENT = Decimal("0.01")


def money(amount):
    """An amount (float, int, str or Decimal) as an exact Decimal, e.g. 19.99 -> Decimal('19.99')."""
    if isinstance(amount, Decimal):
        return amount
    return Decimal(str(amount))


def round_cents(amount):
    """Round to the cent; half a cent rounds up."""
    return money(amount).quantize(CENT, rounding=ROUND_HALF_UP)


def to_cents(amount):
    """An amount in whole cents, e.g. 19.99 -> 1999. Never truncates."""
    return int(round_cents(amount) * 100)


def price_cart(items):
    """Price a cart.

    items is a list of {"sku": ..., "quantity": ...}.
    Returns {"lines": [...], "total": ...} with one line per product:
    {"sku", "quantity", "unit_price", "line_total"}. Money is a float with at most two decimals.
    """
    lines = []
    for sku, quantity in merge_quantities(items).items():
        unit_price = money(PRODUCTS[sku]["price"])
        deal = find_deal(sku)
        if deal is not None and deal["type"] == "percent_off":
            line_total = percent_off(unit_price, quantity, deal["percent"])
        elif deal is not None and deal["type"] == "multi_buy":
            line_total = multi_buy(unit_price, quantity, deal["quantity"], deal["price"])
        else:
            line_total = round_cents(unit_price * quantity)
        lines.append({"sku": sku, "quantity": quantity, "unit_price": unit_price, "line_total": line_total})

    for deal in DEALS:
        if deal["type"] == "buy_get_free":
            apply_buy_get_free(lines, deal)

    total = sum((line["line_total"] for line in lines), Decimal("0"))
    return {
        "lines": [
            {
                "sku": line["sku"],
                "quantity": line["quantity"],
                "unit_price": float(line["unit_price"]),
                "line_total": float(line["line_total"]),
            }
            for line in lines
        ],
        "total": float(round_cents(total)),
    }


def merge_quantities(items):
    """Add up the quantity per product, in case a product is listed twice. Keeps first-seen order."""
    quantities = {}
    for item in items:
        quantities[item["sku"]] = quantities.get(item["sku"], 0) + item["quantity"]
    return quantities


def percent_off(unit_price, quantity, percent):
    """The discount applies to one unit, which is rounded to the cent, then multiplied by the quantity.

    Green tea 4.45 less 10% = 4.005 -> 4.01 each; three cost 12.03.
    """
    discounted_unit = round_cents(money(unit_price) * (100 - money(percent)) / 100)
    return discounted_unit * quantity


def multi_buy(unit_price, quantity, deal_quantity, deal_price):
    """e.g. 3 for 3.00: every full set costs the deal price, the rest the normal price."""
    sets, left_over = divmod(quantity, deal_quantity)
    return round_cents(sets * money(deal_price) + left_over * money(unit_price))


def apply_buy_get_free(lines, deal):
    """Mix and match across the deal's products: buy 2, get 1 free.

    All units of the deal's products count together. For every full group of
    (buy + free) units, `free` units are free, and the free ones are always the
    cheapest units in the cart. Six mugs: the two cheapest are free; five: one.
    """
    in_deal = [line for line in lines if line["sku"] in deal["skus"]]
    units = sum(line["quantity"] for line in in_deal)
    free_units = (units // (deal["buy"] + deal["free"])) * deal["free"]

    # Hand out the free units starting with the cheapest product.
    for line in sorted(in_deal, key=lambda line: line["unit_price"]):
        if free_units == 0:
            break
        free_here = min(free_units, line["quantity"])
        line["line_total"] = round_cents(line["line_total"] - line["unit_price"] * free_here)
        free_units -= free_here

"""What the shop sells, and the deals that are running."""

PRODUCTS = {
    "KETTLE":     {"name": "Kettle",              "price": 19.99},
    "GRINDER":    {"name": "Coffee grinder",      "price": 34.90},
    "TEAPOT":     {"name": "Teapot",              "price": 24.00},
    "TEA-GREEN":  {"name": "Green tea, 100 g",    "price": 4.45},
    "TEA-BLACK":  {"name": "Black tea, 100 g",    "price": 3.80},
    "COFFEE":     {"name": "Coffee beans, 250 g", "price": 7.30},
    "FILTERS":    {"name": "Paper filters, 100",  "price": 2.25},
    "SPOON":      {"name": "Teaspoon",            "price": 1.20},
    "MUG-LARGE":  {"name": "Large mug",           "price": 8.50},
    "MUG-MEDIUM": {"name": "Medium mug",          "price": 6.00},
    "MUG-SMALL":  {"name": "Small mug",           "price": 4.50},
}

# A product is in at most one deal.
DEALS = [
    {"type": "percent_off", "skus": ["TEAPOT"], "percent": 10},
    {"type": "percent_off", "skus": ["TEA-GREEN"], "percent": 10},
    {"type": "percent_off", "skus": ["COFFEE"], "percent": 15},
    {"type": "percent_off", "skus": ["FILTERS"], "percent": 30},
    {"type": "multi_buy", "skus": ["SPOON"], "quantity": 3, "price": 3.00},
    {"type": "buy_get_free", "skus": ["MUG-LARGE", "MUG-MEDIUM", "MUG-SMALL"], "buy": 2, "free": 1},
]


def find_deal(sku):
    """The deal this product is in, or None."""
    for deal in DEALS:
        if sku in deal["skus"]:
            return deal
    return None

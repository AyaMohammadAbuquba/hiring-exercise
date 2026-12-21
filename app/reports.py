"""The daily sales report that finance reads each morning."""

from app import db, pricing


def daily(date):
    """Confirmed orders and their revenue for one day (date is text like 2026-11-03).
    Cancelled orders are left out: they were not sold."""
    orders = db.confirmed_orders_on(date)
    units = {}
    for order in orders:
        for line in order["lines"]:
            units[line["sku"]] = units.get(line["sku"], 0) + line["quantity"]
    return {
        "date": date,
        "orders": len(orders),
        "revenue": float(pricing.round_cents(sum((pricing.money(order["total"]) for order in orders),
                                                 pricing.money(0)))),
        "units_sold": units,
    }

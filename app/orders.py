"""Creates and cancels orders."""

import threading

from app import db, log, pricing, provider_client
from app.provider_client import (  # noqa: F401  (main.py catches these)
    CartMismatch,
    OutOfStock,
    ProviderBusy,
    ProviderUnavailable,
)


class NoSuchOrder(Exception):
    pass


# Requests for the same purchase are handled one at a time in this process, so a
# request that gives up (and cancels what the provider made) can never interleave
# with a request that is storing that provider order as confirmed. Different
# purchases still run in parallel.
_purchase_locks = {}
_purchase_locks_guard = threading.Lock()


def _lock_for(customer_id, request_id):
    with _purchase_locks_guard:
        return _purchase_locks.setdefault((customer_id, request_id), threading.Lock())


def create_order(customer_id, request_id, items):
    """Returns (order, created). created is False if the order already existed.

    One customer + one request_id is one purchase: however often it arrives,
    there is one order and the customer pays once. The same purchase with a
    different cart raises CartMismatch.
    """
    with _lock_for(customer_id, request_id):
        return _create_order(customer_id, request_id, items)


def _create_order(customer_id, request_id, items):
    log.info("orders", "request", customer=customer_id, request_id=request_id,
             items=",".join("%s:%d" % (item["sku"], item["quantity"]) for item in items))

    existing = _seen_before(customer_id, request_id, items)
    if existing is not None:
        return existing, False

    priced = pricing.price_cart(items)
    try:
        provider_order = provider_client.place_order(customer_id, request_id, priced)
    except OutOfStock as refused:
        log.info("orders", "refused", reason="out_of_stock", sku=refused)
        raise
    except CartMismatch:
        log.warn("orders", "refused", reason="cart_mismatch", customer=customer_id, request_id=request_id)
        raise
    except ProviderUnavailable as failed:
        log.error("orders", "failed", reason="provider_unavailable", customer=customer_id, request_id=request_id)
        # We are about to tell the customer it failed: nothing may stay billed at the provider,
        # unless an identical request has already stored that order as ours.
        reference = failed.reference
        if reference is not None and db.find_order(customer_id, request_id) is None:
            provider_client.abandon(reference)
        raise

    # charged is what the provider really billed for this order.
    charged = provider_order["amount_cents"] / 100
    try:
        order_id = db.save_order(customer_id, request_id, provider_order["id"], priced["lines"],
                                 priced["total"], charged)
    except db.DuplicatePurchase:
        # An identical request stored the order a moment ago. It used the same
        # provider reference, so the provider holds one order for both: hand back that one.
        existing = _seen_before(customer_id, request_id, items)
        if existing is not None:
            return existing, False
        raise
    log.info("orders", "stored", order=order_id, total=priced["total"], provider_order=provider_order["id"])
    return db.get_order(order_id), True


def _seen_before(customer_id, request_id, items):
    """The stored order for this purchase, or None. Raises CartMismatch if the cart is different."""
    existing = db.find_order(customer_id, request_id)
    if existing is None:
        return None
    asked = pricing.merge_quantities(items)
    stored = {line["sku"]: line["quantity"] for line in existing["lines"]}
    if asked != stored:
        log.warn("orders", "refused", reason="cart_mismatch", order=existing["order_id"])
        raise CartMismatch(existing["order_id"])
    log.info("orders", "seen_before", order=existing["order_id"])
    return existing


def cancel_order(order_id):
    """The customer changed their mind. Cancelling twice is fine."""
    order = db.get_order(order_id)
    if order is None:
        raise NoSuchOrder()
    if order["status"] == "cancelled":
        return order
    provider_client.cancel_and_refund(order["provider_order_id"])
    db.mark_cancelled(order_id)
    log.info("orders", "cancelled", order=order_id)
    return db.get_order(order_id)

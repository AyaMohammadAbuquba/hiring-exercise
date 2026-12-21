"""Everything we ask of the fulfilment provider goes through here.

The provider reserves the stock, ships the order and bills the customer the
amount we send. docs/provider-api.md describes its API, but it is out of date.
What the provider really does (found by calling the sandbox):

- A create_order call that times out may still have created the order and billed
  the customer. So a retry must reuse the same reference: the provider answers a
  reused reference with 409 duplicate_reference and the order it already has.
- A refusal for lack of stock can leave the lines before the missing one on hold
  under the reference. We release them.
- "Please wait" (429) applies to every create_order call, not just one request,
  and calling before the wait is over starts the wait again. We never call early.
"""

import hashlib
import json
import math
import threading
import time

import provider
from app import config, log, pricing

MAX_SHORT_WAIT = 2.0    # seconds: a wait this short we sit out; a longer one we answer 503
MAX_CALLS = 10          # a hard stop on create_order calls for one request, whatever happens
MAX_REFERENCES = 100  # attempts at one purchase that were given up (and cancelled) before this one


class OutOfStock(Exception):
    pass


class ProviderUnavailable(Exception):
    """We could not get an answer. `reference` is the attempt we gave up on, if one was started."""

    def __init__(self, *args, reference=None):
        super().__init__(*args)
        self.reference = reference


class ProviderBusy(ProviderUnavailable):
    """The provider asked us to wait longer than we keep a customer waiting."""

    def __init__(self, retry_after, reference=None):
        super().__init__(retry_after, reference=reference)
        self.retry_after = retry_after  # whole seconds, rounded up


class CartMismatch(Exception):
    """The provider already has an order under this purchase's reference, with other items."""


# --- The provider's "please wait", shared by every request in this process -------------

_wait_lock = threading.Lock()
_not_before = 0.0  # time.monotonic() before which we must not call create_order


def _wait_turn():
    """Wait for a short "please wait" to pass; raise ProviderBusy if it is a long one."""
    with _wait_lock:
        remaining = _not_before - time.monotonic()
    if remaining <= 0:
        return
    if remaining > MAX_SHORT_WAIT:
        raise ProviderBusy(math.ceil(remaining))
    time.sleep(remaining)


def _must_wait(seconds):
    global _not_before
    with _wait_lock:
        _not_before = max(_not_before, time.monotonic() + seconds)


def reset_wait():
    """Forget any "please wait" (for tests)."""
    global _not_before
    with _wait_lock:
        _not_before = 0.0


# --- Orders ---------------------------------------------------------------------------

def reference_for(customer_id, request_id, generation=0):
    """The provider reference for one purchase. The same purchase always gets the same reference,
    so however often it is sent, the provider creates (and bills) at most one order for it.

    An attempt we gave up on (and cancelled) moves the purchase to the next generation:
    ord-<hash>, then ord-<hash>-1, ord-<hash>-2, ...
    """
    key = json.dumps([customer_id, request_id])
    reference = "ord-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
    return reference if generation == 0 else "%s-%d" % (reference, generation)


def _current_reference(customer_id, request_id):
    """The reference to use for this purchase now, and the live provider order under it (or None).

    Nothing is remembered in this process: the provider's own state says which generation is
    current, so this survives a restart. Not found: use it. Live: that order already exists.
    Cancelled: an earlier attempt was given up, try the next generation.
    """
    for generation in range(MAX_REFERENCES):
        reference = reference_for(customer_id, request_id, generation)
        found = provider.find_order(reference)
        if found.status == 404:
            return reference, None
        if found.status == 200 and found.body["order"]["status"] == "live":
            return reference, found.body["order"]
    log.error("provider", "too_many_attempts", customer=customer_id, request_id=request_id)
    raise ProviderUnavailable("too many attempts")


def place_order(customer_id, request_id, priced):
    """Ask the provider to create the order for this purchase. Returns the provider's order.

    Raises OutOfStock, CartMismatch, ProviderBusy (a long wait) or ProviderUnavailable.
    """
    items = [{"sku": line["sku"], "quantity": line["quantity"]} for line in priced["lines"]]
    amount_cents = pricing.to_cents(priced["total"])  # int(19.99 * 100) is 1998: never truncate money
    reference, live = _current_reference(customer_id, request_id)
    if live is not None:
        # e.g. the provider created it but we stopped before storing it
        log.info("provider", "found_existing", reference=reference, provider_order=live["id"])
        return _same_order(live, items, amount_cents)

    timeouts = 0
    for call in range(1, MAX_CALLS + 1):
        try:
            _wait_turn()
        except ProviderBusy as busy:
            busy.reference = reference
            raise
        log.info("provider", "create_order", attempt=call, reference=reference,
                 customer=customer_id, amount_cents=amount_cents)
        try:
            reply = provider.create_order(reference, customer_id, items, amount_cents,
                                          timeout=config.PROVIDER_TIMEOUT)
        except provider.ProviderTimeout:
            timeouts += 1
            log.warn("provider", "timeout", reference=reference, attempt=timeouts)
            # A timed-out call may have gone through after all. The retry reuses the
            # reference, so the provider answers it with the order it already has.
            if timeouts >= config.MAX_ATTEMPTS:
                break
            time.sleep(config.RETRY_PAUSE)
            continue

        if reply.status == 200:
            log.info("provider", "reply", status=200, provider_order=reply.body["order"]["id"])
            return reply.body["order"]
        if reply.status == 409 and reply.body.get("error") == "duplicate_reference":
            log.info("provider", "reply", status=409, error="duplicate_reference",
                     provider_order=reply.body["order"]["id"])
            return _same_order(reply.body["order"], items, amount_cents)
        if reply.status == 422:
            log.info("provider", "reply", status=422, error=reply.body["error"], sku=reply.body.get("sku"))
            _release(reference)
            if reply.body.get("error") == "insufficient_stock":
                raise OutOfStock(reply.body.get("sku"))
            raise ProviderUnavailable(reply.body.get("error"), reference=reference)
        if reply.status == 429:
            wait = float(reply.retry_after or 0)
            log.warn("provider", "reply", status=429, retry_after=wait)
            _must_wait(wait)
            if wait > MAX_SHORT_WAIT:
                raise ProviderBusy(math.ceil(wait), reference=reference)
            continue  # _wait_turn() sits the short wait out before the next call
        log.warn("provider", "reply", status=reply.status)
        time.sleep(config.RETRY_PAUSE)

    log.error("provider", "gave_up", reference=reference, timeouts=timeouts)
    raise ProviderUnavailable(reference=reference)


def _same_order(provider_order, items, amount_cents):
    """The provider already has an order for this purchase: use it, if it is the same cart."""
    if provider_order["items"] != items or provider_order["status"] != "live":
        log.warn("provider", "reference_mismatch", provider_order=provider_order["id"],
                 status=provider_order["status"])
        raise CartMismatch(provider_order["id"])
    if provider_order["amount_cents"] != amount_cents:
        log.warn("provider", "amount_differs", provider_order=provider_order["id"],
                 billed=provider_order["amount_cents"], expected=amount_cents)
    return provider_order


def abandon(reference):
    """We gave up on this attempt and told the customer it failed: nothing may stay behind at the provider.

    Whatever a timed-out call created under this reference is cancelled and refunded,
    and anything still on hold is released. The purchase's next attempt then uses the
    next generation of the reference.
    """
    found = provider.find_order(reference)
    if found.status == 200:
        order = found.body["order"]
        log.warn("provider", "abandon", reference=reference, provider_order=order["id"],
                 status=order["status"], amount_cents=order["amount_cents"])
        if order["status"] == "live":
            provider.cancel_order(order["id"])
        if order["amount_cents"] != 0:
            provider.set_amount(order["id"], 0)
    _release(reference)


def _release(reference):
    """Nothing may stay on hold for an order that was refused."""
    reply = provider.release(reference)
    log.info("provider", "release", reference=reference, status=reply.status,
             released=len(reply.body.get("released", [])))


def cancel_and_refund(provider_order_id):
    """Cancel an order at the provider (the stock goes back) and give the customer their money back."""
    reply = provider.cancel_order(provider_order_id)
    log.info("provider", "cancel_order", provider_order=provider_order_id, status=reply.status)
    reply = provider.set_amount(provider_order_id, 0)
    log.info("provider", "set_amount", provider_order=provider_order_id, amount_cents=0, status=reply.status)


def stock_levels(skus):
    """Units of each product the provider can still sell."""
    return {sku: provider.stock(sku) for sku in skus}

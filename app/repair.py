"""Puts right the orders that are already wrong.

    uv run python -m app.repair             # repair
    uv run python -m app.repair --dry-run   # only say what would be done

Works on the files named by ORDERS_DB, PROVIDER_STATE and SERVICE_LOG (by
default the files in data/). Every rule is general (no order numbers), and the
repair is safe to run again, also after it was interrupted:

- Each step looks at the state as it is now and only acts where it differs from
  how it should be. A second run finds nothing to do and changes nothing.
- Provider calls are safe to repeat: set_amount sets an absolute amount (never a
  difference), cancel_order on a cancelled order is treated as done, release of
  a hold that is gone does nothing. We call the provider first and then write
  our database, so an interruption between the two is finished by the next run.
- It never creates an order at the provider and never raises what a customer is
  billed: set_amount is only ever called with a lower amount.
- A provider order nobody can tie to a purchase is left alone and reported.
- Shop credit is not touched.
"""

import collections
import sqlite3
import sys
import time

import provider
from app import config, db, log, pricing


class Repair:
    def __init__(self, dry_run):
        self.dry_run = dry_run
        self.actions = []        # (kind, detail)
        self.money = collections.Counter()  # cents refunded, by reason
        self.unresolved = []

    # --- helpers ---------------------------------------------------------------------

    def act(self, kind, **detail):
        self.actions.append((kind, detail))
        if not self.dry_run:
            log.info("repair", kind, **detail)

    def call(self, function, *args):
        """A provider call, sitting out any "please wait"."""
        for _ in range(20):
            reply = function(*args)
            if reply.status != 429:
                return reply
            time.sleep(float(reply.retry_after or 1))
        raise RuntimeError("provider kept asking us to wait")

    def lower_amount(self, provider_order, cents, reason):
        """Bill a provider order `cents`, which must be lower than now. The difference goes back to the customer."""
        now = provider_order["amount_cents"]
        assert 0 <= cents < now, "the repair never raises what a customer is billed"
        self.money[reason] += now - cents
        self.act("refund", provider_order=provider_order["id"], customer=provider_order["customer_id"],
                 from_cents=now, to_cents=cents, reason=reason)
        if not self.dry_run:
            reply = self.call(provider.set_amount, provider_order["id"], cents)
            assert reply.status == 200, (provider_order["id"], reply.status, reply.body)

    def cancel_and_refund(self, provider_order, reason):
        """Cancel at the provider (stock goes back) and bill 0. Safe to repeat."""
        if provider_order["status"] == "live":
            self.act("cancel", provider_order=provider_order["id"], customer=provider_order["customer_id"],
                     reason=reason)
            if not self.dry_run:
                reply = self.call(provider.cancel_order, provider_order["id"])
                assert reply.status in (200, 409), (provider_order["id"], reply.status, reply.body)
        if provider_order["amount_cents"] > 0:
            self.lower_amount(provider_order, 0, reason)

    def write(self, sql_and_params):
        """Write our database in one transaction (skipped on a dry run)."""
        if self.dry_run or not sql_and_params:
            return
        connection = db.connect()
        with connection:
            for sql, params in sql_and_params:
                connection.execute(sql, params)
        connection.close()

    # --- state -----------------------------------------------------------------------

    def load(self):
        connection = db.connect()
        self.ours = [dict(row) for row in connection.execute("SELECT * FROM orders ORDER BY id")]
        for order in self.ours:
            order["lines"] = [dict(row) for row in connection.execute(
                "SELECT rowid, sku, quantity, unit_price, line_total FROM order_lines"
                " WHERE order_id = ? ORDER BY rowid", (order["id"],))]
        connection.close()
        self.theirs = {o["id"]: o for o in self.call(provider.list_orders).body["orders"]}

    # --- the steps -------------------------------------------------------------------

    def run(self):
        db.init()
        self.load()
        self.release_holds()
        self.cancel_duplicate_purchases()
        self.load()
        self.close_orders_whose_provider_order_is_gone()
        self.load()
        self.cancel_unclaimed_provider_orders()
        self.load()
        self.reprice()
        if not self.dry_run and not db.ensure_one_order_per_purchase():
            raise RuntimeError("duplicate purchases remain; the index could not be created")

    def release_holds(self):
        """Nothing may stay on hold for a request that was answered."""
        live_refs = {o["reference"] for o in self.theirs.values() if o["status"] == "live"}
        for hold in self.call(provider.list_holds).body["holds"]:
            if hold["reference"] in live_refs:
                continue
            self.act("release", reference=hold["reference"],
                     items=",".join("%s:%d" % (i["sku"], i["quantity"]) for i in hold["items"]))
            if not self.dry_run:
                self.call(provider.release, hold["reference"])

    def cancel_duplicate_purchases(self):
        """One customer + request_id is one purchase. Keep the first confirmed order, cancel the others."""
        purchases = collections.defaultdict(list)
        for order in self.ours:
            if order["status"] == "confirmed":
                purchases[(order["customer_id"], order["request_id"])].append(order)
        for (customer_id, request_id), orders in purchases.items():
            for extra in orders[1:]:  # self.ours is ordered by id: keep the lowest
                self.act("cancel_duplicate", order=extra["id"], kept=orders[0]["id"],
                         customer=customer_id, request_id=request_id)
                at_provider = self.theirs.get(extra["provider_order_id"])
                if at_provider is not None:
                    self.cancel_and_refund(at_provider, "duplicate_purchase")
                self.write([("UPDATE orders SET status = 'cancelled', charged = 0 WHERE id = ?", (extra["id"],))])

    def close_orders_whose_provider_order_is_gone(self):
        """A confirmed order whose provider order is missing or cancelled cannot be shipped.
        We do not recreate it (that would bill again): it is cancelled and refunded."""
        for order in self.ours:
            if order["status"] != "confirmed":
                continue
            at_provider = self.theirs.get(order["provider_order_id"])
            if at_provider is not None and at_provider["status"] == "live":
                continue
            self.act("close_order", order=order["id"], provider_order=order["provider_order_id"],
                     provider_status=at_provider["status"] if at_provider else "missing")
            if at_provider is not None:
                self.cancel_and_refund(at_provider, "provider_order_gone")
            self.write([("UPDATE orders SET status = 'cancelled', charged = 0 WHERE id = ?", (order["id"],))])

    def cancel_unclaimed_provider_orders(self):
        """Every provider order that is not a confirmed order of ours must end cancelled and billed 0,
        but only when we can show which purchase it came from and that it is not that purchase's order."""
        confirmed_by_provider_id = {o["provider_order_id"]: o for o in self.ours if o["status"] == "confirmed"}
        ours_by_provider_id = {o["provider_order_id"]: o for o in self.ours}
        confirmed_by_purchase = {(o["customer_id"], o["request_id"]): o for o in self.ours if o["status"] == "confirmed"}
        evidence = ServiceLog(config.service_log(), {o["id"]: o for o in self.ours})

        for at_provider in self.theirs.values():
            if at_provider["id"] in confirmed_by_provider_id:
                continue
            if at_provider["status"] == "cancelled" and at_provider["amount_cents"] == 0:
                continue  # already right
            if at_provider["id"] in ours_by_provider_id:
                # It is one of our cancelled orders: those are refunded in full.
                self.cancel_and_refund(at_provider, "our_order_is_cancelled")
                continue
            purchase, why = evidence.purchase_of(at_provider["reference"], at_provider["customer_id"])
            if purchase is None:
                self.unresolved.append((at_provider["id"], at_provider["customer_id"],
                                        at_provider["amount_cents"], why))
                continue
            kept = confirmed_by_purchase.get(purchase)
            if kept is not None:
                # The log shows this call was a retry of a purchase that has its own order.
                self.cancel_and_refund(at_provider, "duplicate_charge")
            elif evidence.answered_failed(purchase):
                # The customer was told this purchase failed, and it has no order.
                self.cancel_and_refund(at_provider, "told_it_failed")
            else:
                self.unresolved.append((at_provider["id"], at_provider["customer_id"], at_provider["amount_cents"],
                                        "purchase %s/%s has no order and no failure answer in the log" % purchase))

    def reprice(self):
        """Every order gets the price list's lines and total. A customer is never billed more than the
        correct total (the difference is refunded) and never billed more afterwards than before."""
        for order in self.ours:
            correct = pricing.price_cart([{"sku": l["sku"], "quantity": l["quantity"]} for l in order["lines"]])
            correct_cents = pricing.to_cents(correct["total"])
            at_provider = self.theirs.get(order["provider_order_id"])
            if order["status"] == "confirmed":
                billed = at_provider["amount_cents"]
                if billed > correct_cents:
                    self.lower_amount(at_provider, correct_cents, "reprice_overcharge")
                    billed = correct_cents
                charged = billed / 100
            else:
                charged = 0.0

            writes = []
            stored = [(l["sku"], l["quantity"], pricing.to_cents(l["unit_price"]), pricing.to_cents(l["line_total"]))
                      for l in order["lines"]]
            wanted = [(l["sku"], l["quantity"], pricing.to_cents(l["unit_price"]), pricing.to_cents(l["line_total"]))
                      for l in correct["lines"]]
            if [s[:2] for s in stored] != [w[:2] for w in wanted]:
                self.unresolved.append((order["provider_order_id"], order["customer_id"], 0,
                                        "order %d lines cannot be repriced in place" % order["id"]))
                continue
            for line, (old, new) in zip(order["lines"], zip(stored, wanted)):
                if old != new:
                    writes.append(("UPDATE order_lines SET unit_price = ?, line_total = ? WHERE rowid = ?",
                                   (new[2] / 100, new[3] / 100, line["rowid"])))
            if pricing.to_cents(order["total"]) != correct_cents:
                writes.append(("UPDATE orders SET total = ? WHERE id = ?", (correct_cents / 100, order["id"])))
            if pricing.to_cents(order["charged"]) != pricing.to_cents(charged):
                writes.append(("UPDATE orders SET charged = ? WHERE id = ?", (charged, order["id"])))
            if writes:
                self.act("reprice", order=order["id"], total_from=order["total"], total_to=correct_cents / 100,
                         charged_from=order["charged"], charged_to=charged)
                self.write(writes)


class ServiceLog:
    """What the service log says about which purchase a provider reference was sent for."""

    def __init__(self, path, ours_by_id):
        self.reference_to_purchase = {}
        self.ambiguous = set()
        self.failed = set()
        open_requests = collections.defaultdict(set)   # customer -> request_ids not answered yet
        try:
            lines = open(path, encoding="utf-8").read().splitlines()
        except FileNotFoundError:
            lines = []
        for line in lines:
            parts = line.split()
            if len(parts) < 4:
                continue
            area, event = parts[2], parts[3]
            kv = dict(part.split("=", 1) for part in parts[4:] if "=" in part)
            if area == "orders" and event == "request":
                open_requests[kv["customer"]].add(kv["request_id"])
            elif area == "provider" and event == "create_order" and "reference" in kv:
                pending = open_requests.get(kv.get("customer"), set())
                if len(pending) == 1:
                    self.reference_to_purchase[kv["reference"]] = (kv["customer"], next(iter(pending)))
                else:
                    self.ambiguous.add(kv["reference"])
            elif area in ("orders", "api") and "customer" in kv and "request_id" in kv:
                # failed / refused / a 409 or 503 answer: the request is answered
                if event == "response" and kv.get("status") == "503" or event == "failed":
                    self.failed.add((kv["customer"], kv["request_id"]))
                if event == "response":
                    open_requests[kv["customer"]].discard(kv["request_id"])
            elif area == "orders" and event in ("stored", "seen_before") and "order" in kv:
                order = ours_by_id.get(int(kv["order"]))
                if order is not None:
                    open_requests[order["customer_id"]].discard(order["request_id"])

    def purchase_of(self, reference, customer_id):
        if reference in self.ambiguous:
            return None, "log has several open requests of this customer when this reference was sent"
        purchase = self.reference_to_purchase.get(reference)
        if purchase is None:
            return None, "reference not in the service log"
        if purchase[0] != customer_id:
            return None, "log customer differs from provider customer"
        return purchase, None

    def answered_failed(self, purchase):
        return purchase in self.failed


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    dry_run = "--dry-run" in argv
    repair = Repair(dry_run)
    repair.run()
    kinds = collections.Counter(kind for kind, _ in repair.actions)
    print("%s: %d actions %s" % ("DRY RUN" if dry_run else "Repaired", len(repair.actions), dict(kinds)))
    for reason, cents in sorted(repair.money.items()):
        print("  refunded %-24s %10.2f" % (reason, cents / 100))
    print("  refunded %-24s %10.2f" % ("TOTAL", sum(repair.money.values()) / 100))
    print("Unresolved, left untouched: %d" % len(repair.unresolved))
    for item in repair.unresolved:
        print("  provider_order=%s customer=%s billed=%.2f: %s" % (item[0], item[1], item[2] / 100, item[3]))
    return repair


if __name__ == "__main__":
    main()

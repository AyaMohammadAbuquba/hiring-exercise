"""Checks repaired data and reconciles every cent against the data before the repair.

    uv run python tools/check_repair.py BEFORE_DIR AFTER_DIR

Each folder holds orders.db and provider-state.json. Both are COPIED to a temp
folder before reading, so this never changes them. Exit code 0 if all checks pass.
"""

import collections
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["PROVIDER_STATE"] = os.path.join(tempfile.mkdtemp(), "unused.json")
from app import pricing  # noqa: E402

DUMP = r"""
import json, sys, provider
provider.use_state_file(sys.argv[1])
holds = provider.list_holds().body["holds"]
stock = {s: provider.stock(s) for s in sys.argv[2:]}
print(json.dumps({"orders": provider.list_orders().body["orders"], "holds": holds, "stock": stock}))
"""


def snapshot(folder):
    work = tempfile.mkdtemp(prefix="check-")
    for name in ("orders.db", "provider-state.json"):
        shutil.copyfile(os.path.join(folder, name), os.path.join(work, name))
    from app.catalog import PRODUCTS
    out = subprocess.run([sys.executable, "-c", DUMP, os.path.join(work, "provider-state.json"), *PRODUCTS],
                         cwd=ROOT, capture_output=True, text=True, check=True)
    state = json.loads(out.stdout)
    connection = sqlite3.connect(os.path.join(work, "orders.db"))
    connection.row_factory = sqlite3.Row
    ours = [dict(r) for r in connection.execute("SELECT * FROM orders ORDER BY id")]
    for o in ours:
        o["lines"] = [dict(r) for r in connection.execute(
            "SELECT sku, quantity, unit_price, line_total FROM order_lines WHERE order_id = ? ORDER BY rowid", (o["id"],))]
    credits = {r[0]: r[1] for r in connection.execute("SELECT customer_id, SUM(amount) FROM credits GROUP BY 1")}
    index = connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'one_confirmed_order_per_purchase'").fetchone()
    connection.close()
    shutil.rmtree(work, ignore_errors=True)
    return {"ours": ours, "theirs": {o["id"]: o for o in state["orders"]}, "holds": state["holds"],
            "stock": state["stock"], "credits": credits, "index": index is not None}


def cents(x):
    return pricing.to_cents(x)


def correct_cents(order):
    return cents(pricing.price_cart([{"sku": l["sku"], "quantity": l["quantity"]} for l in order["lines"]])["total"])


def out_of_pocket(billed_snap, owed_snap):
    """customer -> cents billed across all provider orders in billed_snap, minus the correct
    cost of the confirmed orders in owed_snap (the orders the customer keeps)."""
    billed, owed = collections.Counter(), collections.Counter()
    for p in billed_snap["theirs"].values():
        billed[p["customer_id"]] += p["amount_cents"]
    for o in owed_snap["ours"]:
        if o["status"] == "confirmed":
            owed[o["customer_id"]] += correct_cents(o)
    return {c: billed[c] - owed[c] for c in set(billed) | set(owed)}


def main(before_dir, after_dir):
    before, after = snapshot(before_dir), snapshot(after_dir)
    failures = []

    def check(name, ok, detail=""):
        print("%-4s %s %s" % ("PASS" if ok else "FAIL", name, detail))
        if not ok:
            failures.append(name)

    ours, theirs = after["ours"], after["theirs"]
    confirmed = [o for o in ours if o["status"] == "confirmed"]
    live = [p for p in theirs.values() if p["status"] == "live"]
    print("== Invariants after the repair")
    check("every confirmed order has a live provider order",
          all(theirs.get(o["provider_order_id"], {}).get("status") == "live" for o in confirmed))
    check("every live provider order belongs to exactly one confirmed order",
          sorted(p["id"] for p in live) == sorted(o["provider_order_id"] for o in confirmed),
          "(live %d, confirmed %d)" % (len(live), len(confirmed)))
    check("one confirmed order per purchase",
          len({(o["customer_id"], o["request_id"]) for o in confirmed}) == len(confirmed))
    check("unique index in place", after["index"])
    check("charged == what the provider billed, every order",
          all(cents(o["charged"]) == theirs[o["provider_order_id"]]["amount_cents"] for o in ours))
    check("cancelled orders: cancelled at the provider, billed 0, charged 0",
          all(o["charged"] == 0 and theirs[o["provider_order_id"]]["status"] == "cancelled"
              and theirs[o["provider_order_id"]]["amount_cents"] == 0 for o in ours if o["status"] == "cancelled"))
    check("every order's lines and total match the price list",
          all(cents(o["total"]) == correct_cents(o) and
              [cents(l["line_total"]) for l in o["lines"]] ==
              [cents(l["line_total"]) for l in pricing.price_cart(
                  [{"sku": l["sku"], "quantity": l["quantity"]} for l in o["lines"]])["lines"]] for o in ours))
    check("nobody billed more than the order costs (charged <= total)",
          all(cents(o["charged"]) <= cents(o["total"]) for o in confirmed))
    pocket = out_of_pocket(after, after)
    check("no customer out of pocket", all(v <= 0 for v in pocket.values()),
          "(%d customers)" % sum(v > 0 for v in pocket.values()))
    check("no stock on hold", after["holds"] == [], "(%d holds)" % len(after["holds"]))
    check("credit balances unchanged by the repair", after["credits"] == before["credits"])

    print("\n== Money: every cent reconciled")
    before_theirs = before["theirs"]
    check("no provider order was billed more than before",
          all(theirs[i]["amount_cents"] <= p["amount_cents"] for i, p in before_theirs.items()))
    check("no provider order created or lost", set(theirs) == set(before_theirs))
    before_ours = {o["provider_order_id"]: o for o in before["ours"]}
    reasons = collections.Counter()
    for pid, p in before_theirs.items():
        refunded = p["amount_cents"] - theirs[pid]["amount_cents"]
        if not refunded:
            continue
        mine = before_ours.get(pid)
        if mine is None:
            reasons["provider orders no order of ours pointed to"] += refunded
        elif mine["status"] == "confirmed" and theirs[pid]["status"] == "cancelled":
            reasons["second order of a duplicate purchase"] += refunded
        else:
            reasons["reprice: billed above the price list"] += refunded
    for reason, amount in reasons.items():
        print("     refunded %-45s %9.2f" % (reason, amount / 100))
    total_refunded = sum(reasons.values())
    print("     refunded %-45s %9.2f" % ("TOTAL", total_refunded / 100))

    # Per customer: billed before minus the correct cost of what they keep. Summed with signs this is
    # (billed before - billed after) + (billed after - correct cost) = refunds - absorbed cents.
    before_pocket = out_of_pocket(before, after)
    overpaid = sum(v for v in before_pocket.values() if v > 0)
    absorbed = sum(-v for v in pocket.values() if v < 0)
    absorbed_offsetting = sum(-pocket[c] for c, v in before_pocket.items() if v > 0 and pocket.get(c, 0) < 0)
    absorbed_elsewhere = absorbed - absorbed_offsetting
    print("     before: %d customers out of pocket by %.2f in all (netted per customer)"
          % (sum(v > 0 for v in before_pocket.values()), overpaid / 100))
    print("     underbilled cents the shop absorbs (billed below the price list, not charged extra): %.2f"
          % (absorbed / 100))
    print("       %.2f of it at customers who were also overpaid (nets inside their out-of-pocket figure)"
          % (absorbed_offsetting / 100))
    print("       %.2f of it at customers who were never overpaid (not inside the out-of-pocket figure)"
          % (absorbed_elsewhere / 100))
    signed = sum(before_pocket.values())
    check("signed sum: billed before - correct cost == refunds - absorbed", signed == total_refunded - absorbed,
          "(%.2f == %.2f - %.2f)" % (signed / 100, total_refunded / 100, absorbed / 100))
    check("refunds == out of pocket before + absorbed inside those customers",
          total_refunded == overpaid + absorbed_offsetting,
          "(%.2f == %.2f + %.2f)" % (total_refunded / 100, overpaid / 100, absorbed_offsetting / 100))

    print("\n== Complaints")
    by_id = {o["id"]: o for o in ours}

    def live_for(customer, provider_id):
        return [p for p in live if p["customer_id"] == customer and p["id"] != provider_id]

    if 1209 in by_id:  # this week's named orders; skipped on other data
        for oid in (1209, 1126):
            o = by_id[oid]
            twins = [p for p in live_for(o["customer_id"], o["provider_order_id"])
                     if sorted(map(json.dumps, p["items"])) == sorted(map(json.dumps, theirs[o["provider_order_id"]]["items"]))]
            check("order %d billed once" % oid, not twins and theirs[o["provider_order_id"]]["status"] == "live")
        check("order 1017 total 24.84, charged 24.82", (by_id[1017]["total"], by_id[1017]["charged"]) == (24.84, 24.82))
        check("order 1267 total 19.99, charged 19.98", (by_id[1267]["total"], by_id[1267]["charged"]) == (19.99, 19.98))
        check("order 1111 total and charged 24.00", (by_id[1111]["total"], by_id[1111]["charged"]) == (24.0, 24.0))
    check("grinders back on sale", after["stock"]["GRINDER"] > 0, "(GRINDER stock %d, was %d)"
          % (after["stock"]["GRINDER"], before["stock"]["GRINDER"]))
    day = [o for o in confirmed if o["created_at"].startswith("2026-11-03")]
    print("     report 2026-11-03: %d orders, revenue %.2f" % (len(day), sum(cents(o["total"]) for o in day) / 100))
    over = {c: v for c, v in after["credits"].items() if v > 25}
    print("     note: credit balances above 25.00, left as they are (clawback disabled): %s" % over)

    print("\n%s: %d failed" % ("OK" if not failures else "FAILED", len(failures)))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))

"""Audit report: every provider order that no order of ours points to, and what the repair will do with it.

    uv run python tools/orphan_report.py [DATA_DIR] [OUT_PREFIX]

DATA_DIR (default data) must hold orders.db, provider-state.json and service.log.
They are COPIED to a temp folder first, and the repair runs there as a dry run,
so nothing in DATA_DIR changes and no provider call changes anything. The
classification and refund come from the repair's own dry run, so the report
shows exactly what the repair will do.

Writes OUT_PREFIX.md and OUT_PREFIX.csv (default: ORPHAN-AUDIT).
"""

import csv
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
data_dir = os.path.abspath(sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "data"))
out_prefix = os.path.abspath(sys.argv[2] if len(sys.argv) > 2 else os.path.join(ROOT, "ORPHAN-AUDIT"))

work = tempfile.mkdtemp(prefix="orphan-report-")
for name in ("orders.db", "provider-state.json", "service.log"):
    shutil.copyfile(os.path.join(data_dir, name), os.path.join(work, name))
os.environ.update(ORDERS_DB=os.path.join(work, "orders.db"), PROVIDER_STATE=os.path.join(work, "provider-state.json"),
                  SERVICE_LOG=os.path.join(work, "service.log"))
os.environ.pop("PROVIDER_SEED", None)
sys.path.insert(0, ROOT)

from app import config, repair  # noqa: E402

REASONS = {
    "duplicate_charge": "duplicate retry: the purchase has its own confirmed order",
    "told_it_failed": "failed purchase: the customer was answered 503 and has no order",
}

plan = repair.Repair(dry_run=True)
plan.load()
ours_by_provider_id = {o["provider_order_id"]: o for o in plan.ours}
ours_by_id = {o["id"]: o for o in plan.ours}
confirmed_by_purchase = {(o["customer_id"], o["request_id"]): o for o in plan.ours if o["status"] == "confirmed"}
orphans = [p for p in plan.theirs.values() if p["id"] not in ours_by_provider_id]
evidence = repair.ServiceLog(config.service_log(), ours_by_id)
plan.cancel_unclaimed_provider_orders()  # dry run: only records what it would do
refund_of = {d["provider_order"]: (d["reason"], d["from_cents"] - d["to_cents"])
             for kind, d in plan.actions if kind == "refund"}
log_lines = open(config.service_log(), encoding="utf-8").read().splitlines()


def lines_about(reference, customer_id, request_id, kept):
    """Log lines (numbered) about this reference and this purchase."""
    found = []
    for number, line in enumerate(log_lines, 1):
        if ("reference=%s" % reference) in line:
            found.append((number, line))
        elif request_id and ("customer=%s" % customer_id) in line and ("request_id=%s" % request_id) in line:
            found.append((number, line))
        elif kept is not None and ("stored order=%d " % kept["id"]) in line:
            found.append((number, line))
    # the provider reply that follows each create_order line
    numbers = {n for n, _ in found}
    for n, line in list(found):
        if "create_order" in line and n < len(log_lines) and " provider  " in log_lines[n] and n + 1 not in numbers:
            nxt = log_lines[n]
            if "reply" in nxt or "timeout" in nxt:
                found.append((n + 1, nxt))
    return sorted(found)


rows = []
for p in sorted(orphans, key=lambda p: p["id"]):
    purchase, why = evidence.purchase_of(p["reference"], p["customer_id"])
    customer_id, request_id = purchase if purchase else (p["customer_id"], "")
    kept = confirmed_by_purchase.get(purchase) if purchase else None
    reason, refund = refund_of.get(p["id"], ("UNRESOLVED: " + (why or "no rule matched"), 0))
    rows.append({
        "provider_order_id": p["id"],
        "provider_reference": p["reference"],
        "customer_id": customer_id,
        "request_id": request_id,
        "provider_created_at": p["created_at"],
        "items": ",".join("%s:%d" % (i["sku"], i["quantity"]) for i in p["items"]),
        "billed": "%.2f" % (p["amount_cents"] / 100),
        "classification": REASONS.get(reason, reason),
        "kept_order": "%d (%s)" % (kept["id"], kept["provider_order_id"]) if kept else "",
        "planned_refund": "%.2f" % (refund / 100),
        "action": "cancel_order + set_amount(0)" if refund else "none (left untouched)",
        "evidence": lines_about(p["reference"], customer_id, request_id, kept),
    })
shutil.rmtree(work, ignore_errors=True)

with open(out_prefix + ".csv", "w", newline="", encoding="utf-8") as handle:
    writer = csv.writer(handle)
    columns = [c for c in rows[0] if c != "evidence"] + ["evidence_log_lines"]
    writer.writerow(columns)
    for r in rows:
        writer.writerow([r[c] for c in columns[:-1]] + [" | ".join("L%d: %s" % e for e in r["evidence"])])

total = sum(float(r["planned_refund"]) for r in rows)
by_class = {}
for r in rows:
    count, amount = by_class.get(r["classification"], (0, 0.0))
    by_class[r["classification"]] = (count + 1, amount + float(r["planned_refund"]))

with open(out_prefix + ".md", "w", encoding="utf-8") as handle:
    w = handle.write
    w("# Orphan provider orders: audit\n\n")
    w("Provider orders that no order of ours points to, at the end of the week of 2 to 8 November, and what\n"
      "`app/repair.py` will do with each. Generated by `tools/orphan_report.py` from a dry run of the repair\n"
      "on copies of `data/`: nothing was changed. Line numbers refer to `data/service.log`.\n\n")
    w("A provider order is cancelled and refunded only if the service log ties its reference to one purchase\n"
      "(customer + request_id) and either that purchase has its own confirmed order (a duplicate retry), or\n"
      "the customer was answered 503 for it and it has no order (a failed purchase). Matching customer and\n"
      "cart alone is never used. Anything else would be left untouched and listed as unresolved.\n\n")
    w("| Classification | Orders | Planned refund |\n|---|---:|---:|\n")
    for name, (count, amount) in sorted(by_class.items()):
        w("| %s | %d | %.2f |\n" % (name, count, amount))
    w("| **Total** | **%d** | **%.2f** |\n\n" % (len(rows), total))
    w("Currency: as billed by the provider (the shop's currency); amounts as charged, refunds are full.\n\n")
    w("## Summary\n\n| # | Provider order | Reference | Customer | request_id | Billed | Classification | Kept order | Refund |\n")
    w("|---:|---|---|---|---|---:|---|---|---:|\n")
    for n, r in enumerate(rows, 1):
        w("| %d | %s | `%s` | %s | %s | %s | %s | %s | %s |\n" % (
            n, r["provider_order_id"], r["provider_reference"], r["customer_id"], r["request_id"], r["billed"],
            "duplicate retry" if r["classification"].startswith("duplicate") else
            "failed purchase" if r["classification"].startswith("failed") else r["classification"],
            r["kept_order"] or "-", r["planned_refund"]))
    w("\n## Evidence per order\n")
    for n, r in enumerate(rows, 1):
        w("\n### %d. %s (%s, request_id %s)\n\n" % (n, r["provider_order_id"], r["customer_id"], r["request_id"]))
        w("- Reference: `%s`, created at the provider %s, items %s, billed %s\n" % (
            r["provider_reference"], r["provider_created_at"], r["items"], r["billed"]))
        w("- Classification: %s\n- Kept order: %s\n- Planned: %s, refund %s\n\n```\n" % (
            r["classification"], r["kept_order"] or "none", r["action"], r["planned_refund"]))
        for number, line in r["evidence"]:
            w("L%-5d %s\n" % (number, line))
        w("```\n")

print("%d orphan provider orders, planned refunds %.2f" % (len(rows), total))
for name, (count, amount) in sorted(by_class.items()):
    print("  %-70s %3d %9.2f" % (name, count, amount))
print("unresolved:", sum(1 for r in rows if r["classification"].startswith("UNRESOLVED")))
print("wrote", out_prefix + ".md", "and", out_prefix + ".csv")

# Notes

What was wrong, what I changed, the decisions I made and why, and what I would
still worry about. Money is in the shop's currency as stored (no VAT handling
exists in this service; all amounts are as billed).

## What was wrong

| Complaint | Cause |
|---|---|
| 1, 2. Charged twice / four times | A provider call that **times out still creates and bills the order** (the docs say it does not). Every retry used a new reference, so each retry billed again. A 503 after three timeouts left all of them billed. |
| 1 (also) | Two identical requests at the same moment could both store an order (check-then-insert, no constraint): 3 purchases had two orders. |
| 3. Totals off by a cent | Percent off was taken from the whole line instead of one unit; float rounding (not half up); `int(19.99 * 100)` is 1998, so the provider billed a cent less than our total. |
| 4. Mug deal | Only ever one mug free, whatever the quantity. |
| 5. Out of stock | A refusal for lack of stock leaves the lines before the missing one **on hold** at the provider; we never released them. 22 holds, all 5 spare grinders among them. |
| 6. Lunchtime failures | "Please wait" applies to **every** create_order call, and a call before the wait is over **restarts** the wait (the docs say per request). We waited 0.05 s and called again, so a 30 s wait kept us locked out for ~7 minutes. |
| 7. Daily report | Cancelled orders were counted. |
| Rules not in the complaints | Same request_id with a different cart was not refused; the 25.00 credit cap was not enforced; the 1,000 limit could be bypassed by splitting a product over two lines. |

I found the provider's real behaviour by calling the sandbox (never by reading
its code), and the size of the damage with read-only queries before changing anything.

## What I changed in the service

- **Pricing** (`app/pricing.py`): all money in `Decimal`, half-up to the cent; percent off per unit; mug deal gives `floor(units / 3)` free mugs, the cheapest units, across sizes and lines; whole-cent conversion never truncates.
- **One purchase = one provider order** (`app/provider_client.py`): the reference is derived from customer + request_id, reused on every retry, so a retry after a timeout gets the existing order back (provider answers 409 `duplicate_reference` with the order). Before creating, we look the reference up and adopt a live order.
- **Giving up leaves nothing billed**: after three timeouts or a long wait we answer 503 (as the README and the existing test require) and cancel and refund whatever the provider made for that attempt. A later retry of the same purchase uses the next *generation* of the reference (`-1`, `-2`, ...), found by looking the references up at the provider, so the state survives restarts (tested in separate processes, `tests/test_restart.py`).
- **Holds**: released after every refusal.
- **Please wait**: one shared "not before" time for all requests; ≤ 2 s we wait and carry on; longer, 503 at once with `Retry-After` in whole seconds rounded up, and no provider call until the wait is over (`provider.early_calls()` stays 0).
- **Duplicates**: a per-purchase lock in the process, a re-check inside the write transaction, and a unique index on confirmed orders per (customer, request_id). Same request_id with a different cart: 409.
- **charged** is stored from what the provider billed, not copied from our total.
- **Credit**: refused with 409 above 25.00 balance, checked and written in one locked transaction, in exact decimals.
- **Report**: confirmed orders only. **Quantity**: 1,000 per product after merging lines (422).

API paths and fields are unchanged; the only addition is the `Retry-After` header.

## The repair (`app/repair.py`)

General rules, no order numbers, in this order: release leftover holds; cancel the
later orders of a duplicated purchase; close confirmed orders whose provider order is
gone (none this week); cancel provider orders no order of ours points to **only with
service-log evidence**; reprice every order and refund anything billed above the price
list; add the unique index. `--dry-run` shows the plan without changing anything.

Safety:
- It never calls `create_order` and never raises a bill: `set_amount` only ever lowers, asserted before each call.
- Safe to run again and after an interruption: every step compares the current state with the wanted state; `set_amount` sets an absolute amount, so a repeat cannot refund twice; `cancel_order` on a cancelled order counts as done; provider first, then our database, one transaction per order. The second run on this week's data does 0 actions and leaves all three files byte-identical.
- An orphan the log cannot tie to exactly one purchase is left untouched and reported.

Result on a copy of this week's data (checked by `tools/check_repair.py`, every cent reconciled):

| Refund | Amount |
|---|---:|
| 41 duplicate retries (purchase has its own order) | 960.07 |
| 13 failed purchases (answered 503, no order) | 175.96 |
| 3 second orders of duplicated purchases | 56.23 |
| 19 mug orders billed above the price list | 135.00 |
| **Total** | **1,327.26** |

After it: every confirmed order has exactly one live provider order and the other way
round, `charged` equals what the provider billed everywhere, nobody is out of pocket
(51 customers were, by 1,325.70), no holds, the 3 Nov report shows 71 orders and 1,428.03.
`ORPHAN-AUDIT.md` / `.csv` list all 54 orphan orders with their log lines.

**Why refunds (1,327.26) are not equal to out-of-pocket (1,325.70):** 218 orders were billed
1 or 2 cents *below* the price list (2.85 in all). Of that, 1.56 sits with customers who were
also overpaid, so it nets inside their out-of-pocket figure; the other 1.29 is at customers
who were never overpaid. 1,325.70 + 1.56 = 1,327.26. The checker verifies both identities.

## Decisions and why

- **Never charge customers extra after the fact.** Where the correct price is higher than what was billed (218 orders, 2.85 in all), the total is corrected and `charged` stays at what was billed. The customer agreed to the price shown; taking more later costs more trust than it is worth. Overcharges are refunded.
- **503 after three timeouts, plus cleanup**, rather than returning the order the timeout created: it is what the README and the given test say, and the cleanup keeps "every live provider order belongs to a confirmed order" true.
- **Orphans need log evidence**, not a matching customer and cart: two purchases with the same cart are possible, and cancelling a real order is worse than leaving a duplicate for a person to check.
- **Duplicate purchases keep the lowest order id**; the later one is cancelled and refunded.
- **Shop credit above 25.00 is left as it is.** cust-0114 holds 30.00 and cust-0128 holds 40.00, each from a single grant made before the limit was enforced. These are **historical exceptions, unchanged on purpose**: the credit was given by support as an apology, taking it back is a decision for the business and support, not for a data repair, and the README forbids leaving customers out of pocket but says nothing about taking goodwill back. The new code refuses any further credit for them until their balance is under 25.00. They are reported by the checker so they stay visible.

## What I would still worry about

- **The per-purchase lock is in-process.** It covers the service as started (`uv run uvicorn app.main:app`: one worker by default; `WEB_CONCURRENCY` is not set). With several workers or several machines, two requests for the same purchase could again race between "give up and cancel" and "store as confirmed". The database index still prevents two confirmed orders, but the race could leave a confirmed order whose provider order was cancelled (the customer is refunded, not double charged, and the repair's rules close it). A real fix is a lock in the database, e.g. a `purchases` row claimed with `BEGIN IMMEDIATE` before calling the provider.
- **Run the repair with the service stopped.** It is a single process and assumes nobody else changes orders meanwhile.
- **"Please wait" is held in memory**, so a restart forgets it and the first request after the restart can make one early call (which restarts the provider's wait); that request gets 503.
- The second week of data may hold cases this week did not: a log line missing for an orphan, or several open requests of one customer at once. The repair then leaves the order untouched and reports it; someone has to decide.
- `cancel_order` in the API does not check the provider's replies (existing behaviour); if the provider failed there, our order would say cancelled while the provider still bills.
- The documentation of the provider is out of date in at least three places (timeouts, rate limit scope, holds); I would ask the provider to fix it.

## Tests

79 tests (27 given, 52 new): pricing rules and edge cases, duplicate charges, 503 cleanup,
holds, waits and `Retry-After`, simultaneous identical requests, the give-up race, restarts
in separate processes, credit limit including simultaneous grants, report, quantity limit.
I broke each fix on purpose in a scratch copy to check that its tests fail.

## How I worked

With an AI assistant (Claude Code). I had it probe the provider and size the damage read-only
before any change, show every decision that touched customers' money to me before acting,
check its tests by breaking the code on purpose, and run the repair only on scratch copies.
Places where I corrected it: the reconciliation (its first checker measured against the wrong
baseline), and classifying orphans by log evidence rather than by matching carts (which
changed 7 "failed purchases" into 13). The conversation is in `AI-LOG/`.

**Restore before submitting.** Before submitting, my original working files were no longer
available on my machine. I restored them from the transcript in `AI-LOG/ai.log` with a second
Claude Code session. Files the transcript shows in full were copied from it unchanged. Edits it
shows only in part were rewritten to the behaviour it describes. The restored code gives the same
results as the transcript: 79 tests pass, and the repair rehearsal makes 399 actions, refunds
1,327.26, leaves 0 unresolved and passes every checker check.

## Not done

- The live repair: rehearsed on copies only, waiting for approval.
- A database-level purchase lock for multi-worker deployments (see above).
- Tests that inject an interruption between repair steps (the design covers it; it is tested only by running twice).

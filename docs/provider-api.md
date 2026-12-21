# Fulfilment provider API

Version 1.4. Last revised March 2025.

The provider keeps the stock, ships orders and bills the customer. This
repository contains its sandbox as the Python module `provider`. Every call
returns a `Reply` with `.status` (like an HTTP status), `.body` (a dict) and,
for status 429, `.retry_after`.

```python
import provider
reply = provider.create_order("ref-1", "cust-1", [{"sku": "KETTLE", "quantity": 1}], 1999)
reply.status         # 200
reply.body["order"]  # {"id": "P-000001", "reference": "ref-1", "customer_id": "cust-1", "items": [...],
                     #  "amount_cents": 1999, "status": "live", "created_at": "2026-11-02T07:31:07Z"}
```

## Creating an order

`create_order(reference, customer_id, items, amount_cents, timeout=1.0)`

| Argument | Meaning |
|---|---|
| `reference` | Your own name for this request. Any text. |
| `customer_id` | The customer who is billed. |
| `items` | A list of `{"sku": ..., "quantity": ...}`. Lines are reserved in the order given. |
| `amount_cents` | What the customer is billed, as a whole number of cents. |
| `timeout` | Seconds you are willing to wait for the reply. |

Replies:

| Status | Body | Meaning |
|---|---|---|
| 200 | `{"order": {...}}` | The order was created, the stock is reserved and the customer is billed. |
| 409 | `{"error": "duplicate_reference"}` | This reference has been used before. The request is rejected. |
| 422 | `{"error": "insufficient_stock", "sku": ...}` | There is not enough of this product. The order is refused and no stock is reserved. |
| 422 | `{"error": "invalid_amount"}` or `{"error": "invalid_items"}` | The request makes no sense. |
| 429 | `{"error": "rate_limited"}` | See "Rate limit". |

### Timeouts

If no reply arrives within `timeout` seconds, the call raises
`provider.ProviderTimeout`. A request that timed out was not processed: no
order was created and nobody was billed. Send it again.

References are single-use. Do not send a reference a second time; make a new
one for every attempt.

### Rate limit

When we are busy, a request is answered with status 429 and `retry_after`, a
number of seconds. Wait that long before sending that request again. The limit
is counted per request: your other requests are not affected.

## Looking orders up

| Call | Reply |
|---|---|
| `find_order(reference)` | 200 `{"order": {...}}`, or 404 |
| `get_order(order_id)` | 200 `{"order": {...}}`, or 404 |
| `list_orders(customer_id=None)` | 200 `{"orders": [...]}`: all orders, or one customer's |

An order's `status` is `"live"` or `"cancelled"`.

## Changing an order

`cancel_order(order_id)` cancels a live order and puts its stock back on sale.
It does not change what the customer was billed. Replies: 200 with the order,
404, or 409 `already_cancelled`.

`set_amount(order_id, amount_cents)` changes what the customer is billed for an
order, live or cancelled. If the new amount is lower, the difference is paid
back to the customer at once; if it is higher, the difference is taken from
them at once. Setting it to 0 refunds the order in full. Replies: 200 with the
order, 404, or 422 `invalid_amount`.

## Stock

`stock(sku)` returns how many units of a product can still be sold (a plain
number, not a `Reply`).

`list_holds()` returns 200 `{"holds": [{"reference": ..., "items": [...]}]}`:
stock that is set aside under a reference while an order is being put together.
You should never see any, because a hold is removed as soon as its request has
been answered. `release(reference)` removes a hold by hand and replies 200
`{"released": [...]}`.

## The sandbox

The sandbox behaves like the live service, with these extras for testing:

| Call | What it does |
|---|---|
| `reset(plan=None, stock=None)` | Forget everything and start empty, in memory only. `stock` is a dict like `{"KETTLE": 3}`; products not named have 1000 units. |
| `set_plan(steps)` | How to treat the next `create_order` calls, one step per call: `"ok"`, `"slow"` (answers after 0.3 seconds), `"timeout"` (the call times out) or `("busy", seconds)` (answers 429). Calls after the plan runs out are `"ok"`. |
| `calls()` | The `create_order` calls so far, as `(reference, what happened)`. |
| `use_state_file(path, seed=None)` | Keep orders and stock in a file, so they survive a restart. With a `seed`, calls without a plan misbehave at random, the same way every run. |

The state file is checked when it is loaded. Change it only through the calls
above, never by hand.

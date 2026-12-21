"""Stores orders and customer credit in a SQLite file (see config.orders_db)."""

import sqlite3
from decimal import ROUND_HALF_UP, Decimal

from app import clock, config


def connect():
    connection = sqlite3.connect(config.orders_db())
    connection.row_factory = sqlite3.Row
    return connection


def init():
    """Create the tables if they are not there yet."""
    connection = connect()
    connection.executescript(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id                INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id       TEXT NOT NULL,
            request_id        TEXT NOT NULL,
            status            TEXT NOT NULL,      -- 'confirmed' or 'cancelled'
            provider_order_id TEXT NOT NULL,
            total             REAL NOT NULL,      -- what the order costs
            charged           REAL NOT NULL,      -- what the customer has paid for it
            created_at        TEXT NOT NULL       -- 2026-11-03T14:02:11Z
        );
        CREATE TABLE IF NOT EXISTS order_lines (
            order_id   INTEGER NOT NULL REFERENCES orders (id),
            sku        TEXT NOT NULL,
            quantity   INTEGER NOT NULL,
            unit_price REAL NOT NULL,
            line_total REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS credits (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id TEXT NOT NULL,
            amount      REAL NOT NULL,
            note        TEXT NOT NULL,
            created_at  TEXT NOT NULL
        );
        """
    )
    # Order numbers start at 1001.
    if connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 0:
        connection.execute("DELETE FROM sqlite_sequence WHERE name = 'orders'")
        connection.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('orders', 1000)")
    connection.commit()
    ensure_one_order_per_purchase(connection)
    connection.close()


class DuplicatePurchase(Exception):
    """This customer + request_id already has a confirmed order."""


def ensure_one_order_per_purchase(connection=None):
    """Create the index that allows one confirmed order per customer + request_id.

    Returns True if it is in place. On a database that still holds duplicate
    purchases (last week's data before the repair) it cannot be created yet:
    returns False, and the service still starts. The repair creates it.
    """
    own = connection is None
    if own:
        connection = connect()
    try:
        connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS one_confirmed_order_per_purchase"
            " ON orders (customer_id, request_id) WHERE status = 'confirmed'"
        )
        connection.commit()
        return True
    except sqlite3.IntegrityError:
        connection.rollback()
        return False
    finally:
        if own:
            connection.close()


# --- Orders ----------------------------------------------------------------------

def save_order(customer_id, request_id, provider_order_id, lines, total, charged=None):
    """Insert a confirmed order with its lines and return its id.

    charged is what the provider billed (defaults to total). Raises DuplicatePurchase
    if this purchase already has a confirmed order: the check and the insert are one
    database write, and the unique index backs it up.
    """
    if charged is None:
        charged = total
    connection = connect()
    connection.isolation_level = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        try:
            if connection.execute(
                "SELECT 1 FROM orders WHERE customer_id = ? AND request_id = ? AND status = 'confirmed'",
                (customer_id, request_id),
            ).fetchone() is not None:
                raise DuplicatePurchase()
            cursor = connection.execute(
                "INSERT INTO orders (customer_id, request_id, status, provider_order_id, total, charged, created_at)"
                " VALUES (?, ?, 'confirmed', ?, ?, ?, ?)",
                (customer_id, request_id, provider_order_id, total, charged, clock.timestamp()),
            )
            order_id = cursor.lastrowid
            for line in lines:
                connection.execute(
                    "INSERT INTO order_lines (order_id, sku, quantity, unit_price, line_total) VALUES (?, ?, ?, ?, ?)",
                    (order_id, line["sku"], line["quantity"], line["unit_price"], line["line_total"]),
                )
            connection.execute("COMMIT")
        except sqlite3.IntegrityError:
            connection.execute("ROLLBACK")
            raise DuplicatePurchase()
        except BaseException:
            connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    return order_id


def get_order(order_id):
    """The order with this id, or None."""
    connection = connect()
    row = connection.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    order = to_order(connection, row)
    connection.close()
    return order


def find_order(customer_id, request_id):
    """The order this customer already made with this request_id, or None."""
    connection = connect()
    row = connection.execute(
        "SELECT * FROM orders WHERE customer_id = ? AND request_id = ?"
        " ORDER BY status = 'confirmed' DESC, id LIMIT 1",
        (customer_id, request_id),
    ).fetchone()
    order = to_order(connection, row)
    connection.close()
    return order


def orders_of_customer(customer_id):
    """All of a customer's orders, oldest first."""
    connection = connect()
    rows = connection.execute(
        "SELECT * FROM orders WHERE customer_id = ? ORDER BY id", (customer_id,)
    ).fetchall()
    orders = [to_order(connection, row) for row in rows]
    connection.close()
    return orders


def confirmed_orders_on(date):
    """The confirmed orders placed on a date (text like 2026-11-03), oldest first. Cancelled ones are left out."""
    connection = connect()
    rows = connection.execute(
        "SELECT * FROM orders WHERE substr(created_at, 1, 10) = ? AND status = 'confirmed' ORDER BY id", (date,)
    ).fetchall()
    orders = [to_order(connection, row) for row in rows]
    connection.close()
    return orders


def mark_cancelled(order_id):
    """The order is cancelled and the customer has their money back."""
    connection = connect()
    connection.execute("UPDATE orders SET status = 'cancelled', charged = 0 WHERE id = ?", (order_id,))
    connection.commit()
    connection.close()


def to_order(connection, row):
    if row is None:
        return None
    lines = connection.execute(
        "SELECT sku, quantity, unit_price, line_total FROM order_lines WHERE order_id = ? ORDER BY rowid",
        (row["id"],),
    ).fetchall()
    return {
        "order_id": row["id"],
        "customer_id": row["customer_id"],
        "request_id": row["request_id"],
        "status": row["status"],
        "provider_order_id": row["provider_order_id"],
        "created_at": row["created_at"],
        "lines": [dict(line) for line in lines],
        "total": row["total"],
        "charged": row["charged"],
    }


# --- Customer credit ---------------------------------------------------------------

MAX_CREDIT = Decimal("25.00")  # a customer never holds more shop credit than this


class CreditLimitExceeded(Exception):
    pass


def add_credit(customer_id, amount, note):
    """Give a customer credit to spend in the shop. Returns the new balance.

    Raises CreditLimitExceeded if it would take them above MAX_CREDIT. The check and
    the insert are one locked write, so grants arriving together cannot both slip under.
    """
    connection = connect()
    connection.isolation_level = None
    try:
        try:
            connection.execute("BEGIN IMMEDIATE")
            balance = _credit_balance_exact(connection, customer_id)
            if balance + Decimal(str(amount)) > MAX_CREDIT:
                raise CreditLimitExceeded()
            connection.execute(
                "INSERT INTO credits (customer_id, amount, note, created_at) VALUES (?, ?, ?, ?)",
                (customer_id, amount, note, clock.timestamp()),
            )
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
    return credit_balance(customer_id)


def _credit_balance_exact(connection, customer_id):
    """A customer's credit as an exact Decimal (floats would drift: 10.1 + 10.2 + 4.7)."""
    rows = connection.execute("SELECT amount FROM credits WHERE customer_id = ?", (customer_id,)).fetchall()
    return sum((Decimal(str(row[0])) for row in rows), Decimal("0"))


def credit_balance(customer_id):
    connection = connect()
    balance = _credit_balance_exact(connection, customer_id)
    connection.close()
    return float(balance.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

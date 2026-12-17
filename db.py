"""База магазина: схема, каталог, корзина, заказы, расходы, сводка. Суммы — целые копейки.

Оформление, резервы, оплата и возвраты — в flow.py.
"""
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime

import config

STATUSES = {
    "awaiting_payment": "Ожидает оплаты",
    "paid": "Оплачен",
    "ready": "Готов к выдаче",
    "done": "Выдан",
    "cancelled": "Отменён",
    "refund_pending": "Возврат в обработке",
    "refunded": "Возвращён",
    "expired": "Резерв истёк",
    "payment_conflict": "Поздняя оплата",
}

# Статусы, которые менеджер может выставить вручную (не оплата и не возврат).
FULFILLMENT_STATUSES = {
    "ready": "Готов к выдаче",
    "done": "Выдан",
    "cancelled": "Отменён",
}

PAYMENT_STATUSES = {
    "pending": "Ожидает оплаты",
    "succeeded": "Успешен",
    "canceled": "Отменён",
    "refund_pending": "Возврат в обработке",
    "refund_succeeded": "Возврат выполнен",
    "refund_failed": "Возврат не выполнен",
}

EXPENSE_CATEGORIES = {
    "delivery": "Доставка",
    "ads": "Реклама",
    "packaging": "Упаковка",
    "other": "Прочее",
}

CURRENCY = "RUB"
PROVIDER_SIMULATOR = "simulator"

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    tg_id      INTEGER PRIMARY KEY,
    platform   TEXT NOT NULL DEFAULT 'telegram',
    name       TEXT,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    description TEXT NOT NULL,
    price       INTEGER NOT NULL CHECK (price > 0),
    cost        INTEGER NOT NULL CHECK (cost >= 0),
    available   INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS cart_items (
    user_id    INTEGER NOT NULL REFERENCES users(tg_id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    quantity   INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (user_id, product_id)
);
CREATE TABLE IF NOT EXISTS orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id       INTEGER NOT NULL REFERENCES users(tg_id),
    customer_name TEXT NOT NULL,
    delivery      TEXT NOT NULL,
    payment       TEXT NOT NULL,
    total         INTEGER NOT NULL,
    currency      TEXT NOT NULL DEFAULT 'RUB',
    status        TEXT NOT NULL DEFAULT 'awaiting_payment',
    created_at    TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS order_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    product_name TEXT NOT NULL,
    price        INTEGER NOT NULL,
    cost         INTEGER NOT NULL,
    quantity     INTEGER NOT NULL CHECK (quantity > 0)
);
CREATE TABLE IF NOT EXISTS payments (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id              INTEGER NOT NULL REFERENCES orders(id),
    amount                INTEGER NOT NULL CHECK (amount > 0),
    currency              TEXT NOT NULL DEFAULT 'RUB',
    status                TEXT NOT NULL,
    provider              TEXT NOT NULL DEFAULT 'simulator',
    provider_payment_id   TEXT,
    telegram_payment_id   TEXT,
    created_at            TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at            TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS finance_operations (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    type          TEXT NOT NULL,
    amount        INTEGER NOT NULL CHECK (amount > 0),
    currency      TEXT NOT NULL DEFAULT 'RUB',
    status        TEXT NOT NULL DEFAULT 'succeeded',
    order_id      INTEGER REFERENCES orders(id),
    payment_id    INTEGER REFERENCES payments(id),
    related_id    INTEGER,
    category      TEXT,
    description   TEXT,
    author_tg_id  INTEGER,
    external_id   TEXT,
    confirmed_at  TEXT NOT NULL DEFAULT (datetime('now')),
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_fin_receipt_order
    ON finance_operations(order_id) WHERE type = 'receipt';
CREATE UNIQUE INDEX IF NOT EXISTS uq_fin_refund_order
    ON finance_operations(order_id) WHERE type = 'refund';
CREATE UNIQUE INDEX IF NOT EXISTS uq_payment_charge
    ON payments(telegram_payment_id) WHERE telegram_payment_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS stock (
    product_id INTEGER PRIMARY KEY REFERENCES products(id),
    on_hand    INTEGER NOT NULL DEFAULT 0 CHECK (on_hand >= 0),
    reserved   INTEGER NOT NULL DEFAULT 0 CHECK (reserved >= 0),
    CHECK (reserved <= on_hand)
);
CREATE TABLE IF NOT EXISTS reservations (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id       INTEGER NOT NULL UNIQUE REFERENCES orders(id),
    state          TEXT NOT NULL CHECK (state IN ('active', 'consumed', 'released')),
    expires_at     REAL NOT NULL,
    release_reason TEXT
);
CREATE TABLE IF NOT EXISTS reservation_items (
    reservation_id INTEGER NOT NULL REFERENCES reservations(id),
    product_id     INTEGER NOT NULL REFERENCES products(id),
    quantity       INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (reservation_id, product_id)
);
CREATE TABLE IF NOT EXISTS stock_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    d_on_hand  INTEGER NOT NULL,
    d_reserved INTEGER NOT NULL,
    order_id   INTEGER REFERENCES orders(id),
    actor      TEXT NOT NULL,
    op_key     TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS checkout_requests (
    user_id     INTEGER NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    order_id    INTEGER REFERENCES orders(id),
    error       TEXT,
    PRIMARY KEY (user_id, request_key)
);
CREATE TABLE IF NOT EXISTS refund_jobs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    payment_id      INTEGER NOT NULL UNIQUE REFERENCES payments(id),
    order_id        INTEGER NOT NULL REFERENCES orders(id),
    state           TEXT NOT NULL,
    reason          TEXT NOT NULL,
    operation_key   TEXT NOT NULL UNIQUE,
    attempts        INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error      TEXT
);
CREATE TABLE IF NOT EXISTS sim_provider_refunds (
    operation_key TEXT PRIMARY KEY,
    amount        INTEGER NOT NULL
);
"""

# Цена и себестоимость в копейках.
SEED = [
    ("Каркассон", "Укладывайте плитки и стройте средневековый ландшафт. 2–5 игроков, 30 минут.", 190000, 110000),
    ("Колонизаторы", "Торгуйте ресурсами и стройте поселения на острове Катан. 3–4 игрока.", 320000, 200000),
    ("Диксит", "Ассоциации по сказочным картинкам. 3–6 игроков, подходит для семьи.", 270000, 150000),
    ("Манчкин", "Юмористическая карточная игра про подземелья и сокровища. 3–6 игроков.", 150000, 80000),
    ("Цитадели", "Карточная игра о строительстве города и интригах. 2–8 игроков.", 180000, 100000),
    ("Взрывные котята", "Быстрая карточная игра на выбывание. 2–5 игроков, 15 минут.", 130000, 70000),
]


class FinanceError(Exception):
    def __init__(self, message, code="error"):
        super().__init__(message)
        self.code = code


def _connect():
    conn = sqlite3.connect(config.DB_PATH, isolation_level=None, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def tx():
    """Одна транзакция: либо всё записалось, либо ничего."""
    conn = _connect()
    try:
        for attempt in range(3):  # ограниченный повтор при SQLITE_BUSY
            try:
                conn.execute("BEGIN IMMEDIATE")
                break
            except sqlite3.OperationalError:
                if attempt == 2:
                    raise FinanceError("База занята, повторите запрос", "busy")
                time.sleep(0.2)
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def query(sql, params=()):
    conn = _connect()
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _migrate(conn):
    """Обновляет БД предыдущей версии магазина без потери заказов."""
    cols_products = _columns(conn, "products")
    if "cost" not in cols_products:
        conn.execute("ALTER TABLE products ADD COLUMN cost INTEGER NOT NULL DEFAULT 0")
        # Старые цены были в рублях — один раз переводим в копейки.
        conn.execute("UPDATE products SET price = price * 100")
        conn.execute("UPDATE products SET cost = (price * 55 / 100) WHERE cost = 0")

    cols_orders = _columns(conn, "orders")
    if "currency" not in cols_orders:
        conn.execute("ALTER TABLE orders ADD COLUMN currency TEXT NOT NULL DEFAULT 'RUB'")
        conn.execute("UPDATE orders SET total = total * 100")
    conn.execute("UPDATE orders SET status = 'awaiting_payment' WHERE status = 'new'")

    cols_items = _columns(conn, "order_items")
    if "cost" not in cols_items:
        conn.execute("ALTER TABLE order_items ADD COLUMN cost INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE order_items SET price = price * 100")
        conn.execute(
            "UPDATE order_items SET cost = COALESCE("
            "(SELECT p.cost FROM products p WHERE p.name = order_items.product_name), 0) "
            "WHERE cost = 0"
        )

    if "product_id" not in _columns(conn, "order_items"):
        conn.execute("ALTER TABLE order_items ADD COLUMN product_id INTEGER")
        conn.execute("UPDATE order_items SET product_id = "
                     "(SELECT p.id FROM products p WHERE p.name = order_items.product_name)")
    if "is_sale" not in _columns(conn, "finance_operations"):
        conn.execute("ALTER TABLE finance_operations ADD COLUMN is_sale INTEGER NOT NULL DEFAULT 1")
    # Старые неоплаченные заказы не имели резерва: считаем их истёкшими (без движения склада).
    conn.execute("UPDATE orders SET status = 'expired' WHERE status = 'awaiting_payment' "
                 "AND id NOT IN (SELECT order_id FROM reservations)")
    # Незавершённые возвраты прошлой версии продолжит фоновая задача.
    conn.execute(
        "INSERT OR IGNORE INTO refund_jobs(payment_id, order_id, state, reason, operation_key, next_attempt_at) "
        "SELECT id, order_id, 'refund_pending', 'manager', 'refund-pay-' || id, 0 "
        "FROM payments WHERE status = 'refund_pending'")


def init_db():
    """Создаёт таблицы, мигрирует старую схему и заполняет каталог, если он пуст."""
    conn = _connect()
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    with tx() as c:
        for stmt in SCHEMA.split(";"):
            if stmt.strip():
                c.execute(stmt)
        _migrate(c)
        if c.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            c.executemany(
                "INSERT INTO products(name, description, price, cost) VALUES (?, ?, ?, ?)",
                SEED,
            )
        c.execute("INSERT OR IGNORE INTO stock(product_id) SELECT id FROM products")


# ---------- пользователи и каталог ----------
def upsert_user(tg_id, name):
    with tx() as c:
        c.execute(
            "INSERT INTO users(tg_id, name) VALUES (?, ?) "
            "ON CONFLICT(tg_id) DO UPDATE SET name = excluded.name",
            (tg_id, name),
        )


def list_products():
    return query("SELECT * FROM products WHERE available = 1 ORDER BY id")


def get_product(product_id):
    rows = query("SELECT * FROM products WHERE id = ?", (product_id,))
    return rows[0] if rows else None


# ---------- корзина ----------
def cart_add(user_id, product_id):
    with tx() as c:
        p = c.execute("SELECT available FROM products WHERE id = ?", (product_id,)).fetchone()
        if not p or not p["available"]:
            return False
        c.execute(
            "INSERT INTO cart_items(user_id, product_id, quantity) VALUES (?, ?, 1) "
            "ON CONFLICT(user_id, product_id) DO UPDATE SET quantity = MIN(quantity + 1, 99)",
            (user_id, product_id),
        )
    return True


def cart_change(user_id, product_id, delta):
    with tx() as c:
        row = c.execute(
            "SELECT quantity FROM cart_items WHERE user_id = ? AND product_id = ?",
            (user_id, product_id),
        ).fetchone()
        if not row:
            return None
        new_qty = row["quantity"] + delta
        if new_qty < 1 or new_qty > 99:
            return None
        c.execute(
            "UPDATE cart_items SET quantity = ? WHERE user_id = ? AND product_id = ?",
            (new_qty, user_id, product_id),
        )
        return new_qty


def cart_remove(user_id, product_id):
    with tx() as c:
        c.execute("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?", (user_id, product_id))


def get_cart(user_id):
    items = query(
        "SELECT p.id AS product_id, p.name, p.price, p.cost, ci.quantity "
        "FROM cart_items ci JOIN products p ON p.id = ci.product_id "
        "WHERE ci.user_id = ? AND p.available = 1 ORDER BY p.id",
        (user_id,),
    )
    return items, sum(i["price"] * i["quantity"] for i in items)


# ---------- заказы ----------
def user_orders(user_id):
    return query("SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC", (user_id,))


def list_all_orders():
    return query("SELECT * FROM orders ORDER BY id DESC")


def get_order(order_id, user_id=None):
    sql, params = "SELECT * FROM orders WHERE id = ?", [order_id]
    if user_id is not None:
        sql += " AND user_id = ?"
        params.append(user_id)
    rows = query(sql, params)
    if not rows:
        return None
    items = query(
        "SELECT product_id, product_name, price, cost, quantity FROM order_items WHERE order_id = ? ORDER BY id",
        (order_id,),
    )
    return rows[0], items


def order_cost(order_id):
    row = query(
        "SELECT COALESCE(SUM(cost * quantity), 0) AS cogs FROM order_items WHERE order_id = ?",
        (order_id,),
    )[0]
    return int(row["cogs"])


def new_orders():
    return query(
        "SELECT * FROM orders WHERE status IN ('awaiting_payment', 'paid', 'ready', 'refund_pending', "
        "'payment_conflict') ORDER BY id DESC LIMIT 30"
    )


def set_status(order_id, status):
    """Смена статуса выдачи. Оплату и возврат этим методом поставить нельзя."""
    if status not in FULFILLMENT_STATUSES:
        return None
    with tx() as c:
        row = c.execute("SELECT user_id, status FROM orders WHERE id = ?", (order_id,)).fetchone()
        if not row:
            return None
        if row["status"] not in ("paid", "ready", "done"):
            return None
        if status == "cancelled":
            return None
        c.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        return row["user_id"]


def get_payment_for_order(order_id):
    rows = query(
        "SELECT * FROM payments WHERE order_id = ? ORDER BY id DESC LIMIT 1",
        (order_id,),
    )
    return rows[0] if rows else None


def get_payment(payment_id):
    rows = query("SELECT * FROM payments WHERE id = ?", (payment_id,))
    return rows[0] if rows else None


def add_expense(author_id, category, amount, description, when=None):
    if category not in EXPENSE_CATEGORIES:
        raise FinanceError("Неизвестная категория расхода", "invalid")
    if not isinstance(amount, int) or amount <= 0:
        raise FinanceError("Сумма расхода должна быть положительной", "invalid_amount")
    description = (description or "").strip()
    if not description or len(description) > 200:
        raise FinanceError("Нужно короткое описание (1–200 символов)", "invalid")
    if when:
        try:
            datetime.strptime(when, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            raise FinanceError("Неверная дата расхода", "invalid")
    with tx() as c:
        if when:
            cur = c.execute(
                "INSERT INTO finance_operations(type, amount, currency, status, category, description, "
                "author_tg_id, confirmed_at) VALUES ('expense', ?, 'RUB', 'succeeded', ?, ?, ?, ?)",
                (amount, category, description, author_id, when),
            )
        else:
            cur = c.execute(
                "INSERT INTO finance_operations(type, amount, currency, status, category, description, "
                "author_tg_id) VALUES ('expense', ?, 'RUB', 'succeeded', ?, ?, ?)",
                (amount, category, description, author_id),
            )
        return cur.lastrowid


def cancel_expense(op_id, author_id):
    with tx() as c:
        row = c.execute("SELECT * FROM finance_operations WHERE id = ?", (op_id,)).fetchone()
        if not row or row["type"] != "expense":
            raise FinanceError("Расход не найден", "not_found")
        if row["status"] != "succeeded":
            raise FinanceError("Этот расход уже отменён", "already")
        c.execute(
            "UPDATE finance_operations SET status = 'cancelled' WHERE id = ?",
            (op_id,),
        )
        c.execute(
            "INSERT INTO finance_operations(type, amount, currency, status, related_id, category, "
            "description, author_tg_id) VALUES ('expense_cancel', ?, 'RUB', 'succeeded', ?, ?, ?, ?)",
            (
                row["amount"],
                op_id,
                row["category"],
                f"Отмена расхода № {op_id}: {row['description']}",
                author_id,
            ),
        )


def list_operations(date_from=None, date_to=None):
    sql = "SELECT * FROM finance_operations WHERE 1=1"
    params = []
    if date_from:
        sql += " AND confirmed_at >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND confirmed_at <= ?"
        params.append(date_to)
    sql += " ORDER BY confirmed_at DESC, id DESC"
    return query(sql, params)


def _sum_ops(date_from, date_to, op_type):
    sql = (
        "SELECT COALESCE(SUM(amount), 0) AS s FROM finance_operations "
        "WHERE type = ? AND status = 'succeeded'"
    )
    params = [op_type]
    if date_from:
        sql += " AND confirmed_at >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND confirmed_at <= ?"
        params.append(date_to)
    return int(query(sql, params)[0]["s"])


def _cogs_for(date_from, date_to, op_type):
    sql = (
        "SELECT COALESCE(SUM(oi.cost * oi.quantity), 0) AS s "
        "FROM order_items oi "
        "JOIN finance_operations fo ON fo.order_id = oi.order_id "
        "WHERE fo.type = ? AND fo.status = 'succeeded' AND fo.is_sale = 1"
    )
    params = [op_type]
    if date_from:
        sql += " AND fo.confirmed_at >= ?"
        params.append(date_from)
    if date_to:
        sql += " AND fo.confirmed_at <= ?"
        params.append(date_to)
    return int(query(sql, params)[0]["s"])


def summary(date_from=None, date_to=None):
    receipts = _sum_ops(date_from, date_to, "receipt")
    refunds = _sum_ops(date_from, date_to, "refund")
    expenses = _sum_ops(date_from, date_to, "expense")
    cogs_paid = _cogs_for(date_from, date_to, "receipt")
    cogs_refunded = _cogs_for(date_from, date_to, "refund")
    cashflow = receipts - refunds - expenses
    result = receipts - refunds - cogs_paid + cogs_refunded - expenses
    return {
        "date_from": date_from,
        "date_to": date_to,
        "currency": CURRENCY,
        "receipts": receipts,
        "refunds": refunds,
        "expenses": expenses,
        "cogs_paid": cogs_paid,
        "cogs_refunded": cogs_refunded,
        "cashflow": cashflow,
        "result": result,
    }


def order_to_dict(order, items, payment=None):
    cogs = sum(i["cost"] * i["quantity"] for i in items)
    return {
        "id": order["id"],
        "user_id": order["user_id"],
        "customer_name": order["customer_name"],
        "delivery": order["delivery"],
        "payment": order["payment"],
        "total": order["total"],
        "currency": order["currency"] if "currency" in order.keys() else CURRENCY,
        "status": order["status"],
        "status_title": STATUSES.get(order["status"], order["status"]),
        "created_at": order["created_at"],
        "cogs": cogs,
        "items": [
            {
                "product_name": i["product_name"],
                "price": i["price"],
                "cost": i["cost"],
                "quantity": i["quantity"],
            }
            for i in items
        ],
        "payment_record": dict(payment) if payment else None,
    }

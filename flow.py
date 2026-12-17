"""Склад, резервы, оплата и возвраты. Каждый переход — одна транзакция BEGIN IMMEDIATE."""
import hashlib
import json

import config
import db
import lab
from db import FinanceError, tx


def _log(c, kind, product_id, d_on_hand, d_reserved, order_id, actor, op_key):
    c.execute(
        "INSERT INTO stock_log(kind, product_id, d_on_hand, d_reserved, order_id, actor, op_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (kind, product_id, d_on_hand, d_reserved, order_id, str(actor), op_key),
    )


def _move(c, kind, product_id, d_on_hand, d_reserved, order_id, actor, op_key):
    """Единственное место, где меняются остатки. CHECK в таблице не даст уйти в минус."""
    c.execute("INSERT OR IGNORE INTO stock(product_id) VALUES (?)", (product_id,))
    c.execute(
        "UPDATE stock SET on_hand = on_hand + ?, reserved = reserved + ? WHERE product_id = ?",
        (d_on_hand, d_reserved, product_id),
    )
    _log(c, kind, product_id, d_on_hand, d_reserved, order_id, actor, op_key)


def _one(c, sql, *params):
    return c.execute(sql, params).fetchone()


# ---------- поступление ----------
def receive_stock(product_id, qty, actor, key):
    if type(product_id) is not int or type(qty) is not int or not 1 <= qty <= 100000:
        raise FinanceError("Количество — целое число от 1 до 100000", "invalid")
    if not key or len(str(key)) > 80:
        raise FinanceError("Нужен ключ операции", "invalid")
    op_key = f"receive:{key}"
    with tx() as c:
        old = _one(c, "SELECT * FROM stock_log WHERE op_key = ?", op_key)
        if old:
            if (old["product_id"], old["d_on_hand"]) != (product_id, qty):
                raise FinanceError("Этот ключ уже использован для другого поступления", "key_conflict")
            return "already"
        if not _one(c, "SELECT 1 FROM products WHERE id = ?", product_id):
            raise FinanceError("Товар не найден", "not_found")
        _move(c, "receipt", product_id, qty, 0, None, actor, op_key)
        return "created"


# ---------- оформление ----------
def place_order(user_id, request_key, customer_name, delivery, items=None, payment="Учебный имитатор"):
    """Заказ + резерв всех позиций или отказ целиком.

    items: {product_id: qty}; None — взять корзину. Повтор с тем же ключом возвращает
    прежний результат. Цены и сумму определяет только сервер.
    """
    request_key = str(request_key or "")
    if not 1 <= len(request_key) <= 80:
        raise FinanceError("Нужен ключ запроса", "invalid")
    with tx() as c:
        from_cart = items is None
        if from_cart:
            items = {
                r["product_id"]: r["quantity"]
                for r in c.execute("SELECT product_id, quantity FROM cart_items WHERE user_id = ?", (user_id,))
            }
        if any(type(p) is not int or type(q) is not int or not 1 <= q <= 99 for p, q in items.items()):
            raise FinanceError("Неверный состав заказа", "invalid")
        fingerprint = hashlib.sha256(json.dumps(sorted(items.items())).encode()).hexdigest()
        old = _one(c, "SELECT * FROM checkout_requests WHERE user_id = ? AND request_key = ?",
                   user_id, request_key)
        if old:
            # Пустая корзина после успешного оформления — это тоже повтор.
            if items and old["fingerprint"] != fingerprint:
                raise FinanceError("Этот ключ запроса уже использован с другим составом", "key_conflict")
            return {"order_id": old["order_id"], "error": old["error"], "replay": True}
        if not items:
            return {"order_id": None, "error": "Корзина пуста", "replay": False}
        c.execute("INSERT OR IGNORE INTO users(tg_id, name) VALUES (?, ?)", (user_id, customer_name))

        rows, short = [], []
        for pid in sorted(items):  # один устойчивый порядок
            p = _one(c, "SELECT p.*, COALESCE(s.on_hand - s.reserved, 0) AS free FROM products p "
                        "LEFT JOIN stock s ON s.product_id = p.id WHERE p.id = ? AND p.available = 1", pid)
            if not p:
                raise FinanceError("Товар не найден или снят с продажи", "not_found")
            if p["free"] < items[pid]:
                short.append(f"{p['name']} (доступно {p['free']})")
            rows.append(p)
        if short:
            error = "Сейчас нет в наличии: " + ", ".join(short)
            c.execute("INSERT INTO checkout_requests VALUES (?, ?, ?, NULL, ?)",
                      (user_id, request_key, fingerprint, error))
            return {"order_id": None, "error": error, "replay": False}

        total = sum(p["price"] * items[p["id"]] for p in rows)
        order_id = c.execute(
            "INSERT INTO orders(user_id, customer_name, delivery, payment, total, currency, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'awaiting_payment')",
            (user_id, customer_name, delivery, payment, total, db.CURRENCY),
        ).lastrowid
        res_id = c.execute(
            "INSERT INTO reservations(order_id, state, expires_at) VALUES (?, 'active', ?)",
            (order_id, lab.now() + config.RESERVATION_TTL),
        ).lastrowid
        for p in rows:
            pid, qty = p["id"], items[p["id"]]
            c.execute("INSERT INTO order_items(order_id, product_id, product_name, price, cost, quantity) "
                      "VALUES (?, ?, ?, ?, ?, ?)", (order_id, pid, p["name"], p["price"], p["cost"], qty))
            c.execute("INSERT INTO reservation_items VALUES (?, ?, ?)", (res_id, pid, qty))
            _move(c, "reserve", pid, 0, qty, order_id, user_id, f"reserve:{order_id}:{pid}")
            lab.crash_point("checkout_mid")
        c.execute("INSERT INTO payments(order_id, amount, currency, status, provider) "
                  "VALUES (?, ?, ?, 'pending', ?)", (order_id, total, db.CURRENCY, db.PROVIDER_SIMULATOR))
        c.execute("INSERT INTO checkout_requests VALUES (?, ?, ?, ?, NULL)",
                  (user_id, request_key, fingerprint, order_id))
        c.executemany("DELETE FROM cart_items WHERE user_id = ? AND product_id = ?",
                      [(user_id, pid) for pid in items])
        return {"order_id": order_id, "error": None, "replay": False}


# ---------- освобождение ----------
def _release(c, res, reason, actor):
    """Освобождает только активный резерв — поэтому ровно один раз."""
    order_status = "expired" if reason == "expired" else "cancelled"
    c.execute("UPDATE reservations SET state = 'released', release_reason = ? WHERE id = ?",
              (reason, res["id"]))
    for i in c.execute("SELECT * FROM reservation_items WHERE reservation_id = ? ORDER BY product_id",
                       (res["id"],)).fetchall():
        _move(c, "release", i["product_id"], 0, -i["quantity"], res["order_id"], actor,
              f"release:{res['order_id']}:{i['product_id']}")
    c.execute("UPDATE orders SET status = ? WHERE id = ?", (order_status, res["order_id"]))


def cancel_order(order_id, user_id):
    with tx() as c:
        order = _one(c, "SELECT * FROM orders WHERE id = ? AND user_id = ?", order_id, user_id)
        if not order:
            raise FinanceError("Заказ не найден", "not_found")
        res = _one(c, "SELECT * FROM reservations WHERE order_id = ?", order_id)
        if res and res["state"] == "released":
            return order["status"]
        if not res or res["state"] != "active":
            raise FinanceError("Оплаченный заказ отменить нельзя — только полный возврат", "wrong_status")
        _release(c, res, "expired" if lab.now() >= res["expires_at"] else "cancelled", user_id)
        c.execute("UPDATE payments SET status = 'canceled', updated_at = datetime('now') "
                  "WHERE order_id = ? AND status = 'pending'", (order_id,))
        return _one(c, "SELECT status FROM orders WHERE id = ?", order_id)["status"]


def expire_due():
    """Освобождает просроченные резервы. Вызывается при запуске и каждые EXPIRY_INTERVAL секунд."""
    with tx() as c:
        due = c.execute("SELECT * FROM reservations WHERE state = 'active' AND expires_at <= ?",
                        (lab.now(),)).fetchall()
        for res in due:
            _release(c, res, "expired", "system")
        return [r["order_id"] for r in due]


# ---------- события платежа (доверенный источник: имитатор на сервере) ----------
def _add_job(c, payment_id, order_id, reason, delay):
    c.execute(
        "INSERT OR IGNORE INTO refund_jobs(payment_id, order_id, state, reason, operation_key, next_attempt_at) "
        "VALUES (?, ?, 'refund_pending', ?, ?, ?)",
        (payment_id, order_id, reason, f"refund-pay-{payment_id}", lab.now() + delay),
    )


def payment_succeeded(payment_id, amount, currency, external_id=None):
    """Возвращает (результат, order_id): 'sale' | 'late' | 'already'."""
    with tx() as c:
        pay = _one(c, "SELECT * FROM payments WHERE id = ?", payment_id)
        if not pay:
            raise FinanceError("Платёж не найден", "not_found")
        order = _one(c, "SELECT * FROM orders WHERE id = ?", pay["order_id"])
        if (amount, currency) != (order["total"], order["currency"]) or \
                (pay["amount"], pay["currency"]) != (order["total"], order["currency"]):
            raise FinanceError("Сумма или валюта платежа не совпадают с заказом", "mismatch")
        oid = order["id"]
        if pay["status"] in ("succeeded", "refund_pending", "refund_succeeded") or \
                _one(c, "SELECT 1 FROM finance_operations WHERE order_id = ? AND type = 'receipt'", oid):
            return "already", oid

        res = _one(c, "SELECT * FROM reservations WHERE order_id = ?", oid)
        # При равенстве времени срок уже истёк, даже если фоновая задача ещё не сработала.
        is_sale = bool(res and res["state"] == "active" and lab.now() < res["expires_at"])
        ext = external_id or f"sim-pay-{payment_id}"
        c.execute("UPDATE payments SET status = 'succeeded', provider_payment_id = ?, "
                  "updated_at = datetime('now') WHERE id = ?", (ext, payment_id))
        c.execute(
            "INSERT INTO finance_operations(type, amount, currency, status, order_id, payment_id, "
            "description, author_tg_id, external_id, is_sale) "
            "VALUES ('receipt', ?, ?, 'succeeded', ?, ?, ?, ?, ?, ?)",
            (order["total"], order["currency"], oid, payment_id,
             f"Поступление по заказу № {oid}" + ("" if is_sale else " (поздняя оплата, будет возвращено)"),
             order["user_id"], ext, int(is_sale)),
        )
        if is_sale:
            c.execute("UPDATE reservations SET state = 'consumed' WHERE id = ?", (res["id"],))
            for i in c.execute("SELECT * FROM reservation_items WHERE reservation_id = ? ORDER BY product_id",
                               (res["id"],)).fetchall():
                _move(c, "sale", i["product_id"], -i["quantity"], -i["quantity"], oid, "payment",
                      f"sale:{oid}:{i['product_id']}")
            c.execute("UPDATE orders SET status = 'paid' WHERE id = ?", (oid,))
        else:
            if res and res["state"] == "active":
                _release(c, res, "expired", "payment")
            c.execute("UPDATE orders SET status = 'payment_conflict' WHERE id = ?", (oid,))
            _add_job(c, payment_id, oid, "late_payment", 0)
    if not is_sale:
        lab.crash_point("after_late_payment")
    return ("sale" if is_sale else "late"), oid


def payment_canceled(payment_id):
    """Отмена попытки оплаты. Запоздалое событие не затирает успешный платёж."""
    with tx() as c:
        if not _one(c, "SELECT 1 FROM payments WHERE id = ?", payment_id):
            raise FinanceError("Платёж не найден", "not_found")
        changed = c.execute("UPDATE payments SET status = 'canceled', updated_at = datetime('now') "
                            "WHERE id = ? AND status = 'pending'", (payment_id,)).rowcount
        return "canceled" if changed else "ignored"


def retry_payment(order_id, user_id):
    """Один платёж на заказ: отменённая попытка возвращается в pending, пока жив резерв."""
    with tx() as c:
        order = _one(c, "SELECT * FROM orders WHERE id = ? AND user_id = ?", order_id, user_id)
        if not order:
            raise FinanceError("Заказ не найден", "not_found")
        pay = _one(c, "SELECT * FROM payments WHERE order_id = ? ORDER BY id DESC LIMIT 1", order_id)
        res = _one(c, "SELECT * FROM reservations WHERE order_id = ?", order_id)
        if not pay or not res or res["state"] != "active" or lab.now() >= res["expires_at"]:
            raise FinanceError("Резерв закончился или заказ уже оплачен", "wrong_status")
        c.execute("UPDATE payments SET status = 'pending' WHERE id = ? AND status = 'canceled'", (pay["id"],))
        return pay["id"]


# ---------- возвраты ----------
def start_refund(order_id):
    """Только создаёт задание. Деньги и склад не меняются до подтверждения."""
    with tx() as c:
        order = _one(c, "SELECT * FROM orders WHERE id = ?", order_id)
        if not order:
            raise FinanceError("Заказ не найден", "not_found")
        if order["status"] not in ("paid", "ready", "done"):
            raise FinanceError("Вернуть можно только оплаченный заказ и только один раз", "wrong_status")
        pay = _one(c, "SELECT * FROM payments WHERE order_id = ? AND status = 'succeeded'", order_id)
        if not pay:
            raise FinanceError("Нет успешного платежа", "wrong_status")
        c.execute("UPDATE payments SET status = 'refund_pending', updated_at = datetime('now') WHERE id = ?",
                  (pay["id"],))
        c.execute("UPDATE orders SET status = 'refund_pending' WHERE id = ?", (order_id,))
        _add_job(c, pay["id"], order_id, "manager", config.REFUND_DELAY)
        return pay["id"]


def retry_refund_now(job_id):
    with tx() as c:
        if not c.execute("UPDATE refund_jobs SET next_attempt_at = 0 WHERE id = ? AND state = 'refund_pending'",
                         (job_id,)).rowcount:
            raise FinanceError("Нет ожидающего возврата", "wrong_status")


def take_due_refunds():
    """Забирает задания и отодвигает следующую попытку, чтобы два процесса не работали одновременно."""
    with tx() as c:
        jobs = c.execute("SELECT * FROM refund_jobs WHERE state = 'refund_pending' AND next_attempt_at <= ?",
                         (lab.now(),)).fetchall()
        for j in jobs:
            c.execute("UPDATE refund_jobs SET attempts = attempts + 1, next_attempt_at = ? WHERE id = ?",
                      (lab.now() + config.EXPIRY_INTERVAL, j["id"]))
        return [dict(j, attempts=j["attempts"] + 1) for j in jobs]


def refund_failed(job_id, error):
    with tx() as c:
        c.execute("UPDATE refund_jobs SET last_error = ? WHERE id = ? AND state = 'refund_pending'",
                  (str(error)[:200], job_id))


def refund_confirmed(job_id):
    """Одна транзакция: деньги возвращены один раз, товар — только для принятой продажи."""
    with tx() as c:
        job = _one(c, "SELECT * FROM refund_jobs WHERE id = ?", job_id)
        if not job or job["state"] != "refund_pending":
            return "already"
        oid = job["order_id"]
        order = _one(c, "SELECT * FROM orders WHERE id = ?", oid)
        receipt = _one(c, "SELECT * FROM finance_operations WHERE order_id = ? AND type = 'receipt'", oid)
        is_sale = receipt["is_sale"] if receipt else 1
        c.execute(
            "INSERT INTO finance_operations(type, amount, currency, status, order_id, payment_id, "
            "description, external_id, is_sale) VALUES ('refund', ?, ?, 'succeeded', ?, ?, ?, ?, ?)",
            (order["total"], order["currency"], oid, job["payment_id"],
             f"Полный возврат по заказу № {oid}" + ("" if is_sale else " (поздняя оплата)"),
             job["operation_key"], is_sale),
        )
        c.execute("UPDATE refund_jobs SET state = 'refund_succeeded', last_error = NULL WHERE id = ?", (job_id,))
        c.execute("UPDATE payments SET status = 'refund_succeeded', updated_at = datetime('now') WHERE id = ?",
                  (job["payment_id"],))
        if is_sale:
            for i in c.execute("SELECT * FROM order_items WHERE order_id = ? ORDER BY product_id", (oid,)).fetchall():
                if i["product_id"] is not None:
                    _move(c, "return", i["product_id"], i["quantity"], 0, oid, "refund",
                          f"return:{oid}:{i['id']}")
            c.execute("UPDATE orders SET status = 'refunded' WHERE id = ?", (oid,))
        return "created"


# ---------- чтение ----------
def stock_overview():
    return db.query(
        "SELECT p.id, p.name, COALESCE(s.on_hand, 0) AS on_hand, COALESCE(s.reserved, 0) AS reserved, "
        "COALESCE(s.on_hand - s.reserved, 0) AS available FROM products p "
        "LEFT JOIN stock s ON s.product_id = p.id ORDER BY p.id")


def available(product_id):
    rows = db.query("SELECT on_hand - reserved AS a FROM stock WHERE product_id = ?", (product_id,))
    return rows[0]["a"] if rows else 0


def reservation_for(order_id):
    rows = db.query("SELECT * FROM reservations WHERE order_id = ?", (order_id,))
    return rows[0] if rows else None


def seconds_left(order_id):
    r = reservation_for(order_id)
    return max(0, int(r["expires_at"] - lab.now())) if r and r["state"] == "active" else 0


def active_reservations():
    rows = db.query(
        "SELECT r.order_id, r.expires_at, o.customer_name, "
        "GROUP_CONCAT(i.product_name || ' × ' || i.quantity, ', ') AS items "
        "FROM reservations r JOIN orders o ON o.id = r.order_id JOIN order_items i ON i.order_id = o.id "
        "WHERE r.state = 'active' GROUP BY r.id ORDER BY r.expires_at")
    return [dict(r, seconds_left=max(0, int(r["expires_at"] - lab.now()))) for r in rows]


def stock_log(limit=200):
    return [dict(r) for r in db.query(
        "SELECT l.*, p.name AS product FROM stock_log l JOIN products p ON p.id = l.product_id "
        "ORDER BY l.id DESC LIMIT ?", (limit,))]


def refund_jobs():
    return [dict(r) for r in db.query("SELECT * FROM refund_jobs ORDER BY id DESC")]

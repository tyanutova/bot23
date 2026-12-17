"""Проверка логики магазина и финансов без Telegram: python -m unittest"""
import os
import tempfile
import unittest
import uuid

import config
import db
import flow
import worker
from money import parse_positive_rubles, rub


def make_order(user, product_id=1, qty=1):
    return flow.place_order(user, uuid.uuid4().hex, "Аня", "Самовывоз", items={product_id: qty})["order_id"]


def stock_all(qty=10):
    for p in db.list_products():
        flow.receive_stock(p["id"], qty, 99, f"init-{p['id']}")


def confirm(order_id):
    pay = db.get_payment_for_order(order_id)
    return flow.payment_succeeded(pay["id"], pay["amount"], pay["currency"])[0]


def refund(order_id):
    flow.start_refund(order_id)
    worker.tick()


class ShopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config.DB_PATH = os.path.join(tempfile.mkdtemp(), "shop.db")
        db.init_db()
        stock_all()
        db.upsert_user(1, "Аня")
        db.upsert_user(2, "Борис")

    def test_catalog_has_five_plus(self):
        self.assertGreaterEqual(len(db.list_products()), 5)

    def test_full_flow(self):
        db.cart_add(1, 1)
        db.cart_add(1, 1)
        db.cart_add(1, 2)
        self.assertEqual(db.cart_change(1, 1, -1), 1)
        self.assertIsNone(db.cart_change(1, 1, -1))
        db.cart_remove(1, 2)
        items, total = db.get_cart(1)
        self.assertEqual(total, 190000)
        self.assertEqual(db.get_cart(2), ([], 0))
        oid = flow.place_order(1, "k1", "Аня", "Самовывоз")["order_id"]
        self.assertIsNotNone(oid)
        self.assertEqual(flow.place_order(1, "k1", "Аня", "Самовывоз")["order_id"], oid)
        self.assertEqual(len(db.user_orders(1)), 1)
        self.assertEqual(db.user_orders(2), [])
        self.assertIsNone(db.get_order(oid, 2))
        order, its = db.get_order(oid, 1)
        self.assertEqual(order["status"], "awaiting_payment")
        self.assertEqual(order["total"], 190000)
        self.assertEqual(its[0]["price"], 190000)
        self.assertEqual(its[0]["cost"], 110000)
        db._connect().execute("UPDATE products SET price = 500000 WHERE id = 1")
        order, its = db.get_order(oid, 1)
        self.assertEqual((order["total"], its[0]["price"], its[0]["cost"]), (190000, 190000, 110000))

    def test_empty_cart(self):
        self.assertIsNone(flow.place_order(2, "empty", "Борис", "Самовывоз")["order_id"])


class FinanceTests(unittest.TestCase):
    def setUp(self):
        config.DB_PATH = os.path.join(tempfile.mkdtemp(), "fin.db")
        config.REFUND_DELAY = 0
        db.init_db()
        stock_all()
        db.upsert_user(1, "Аня")
        db.upsert_user(99, "Менеджер")

    def test_pending_not_in_summary(self):
        oid = make_order(1)
        self.assertEqual(db.summary()["receipts"], 0)
        self.assertEqual(db.get_order(oid)[0]["status"], "awaiting_payment")

    def test_success_creates_one_receipt(self):
        oid = make_order(1)
        self.assertEqual(confirm(oid), "sale")
        self.assertEqual(confirm(oid), "already")
        s = db.summary()
        self.assertEqual((s["receipts"], s["cogs_paid"], s["result"]), (190000, 110000, 80000))

    def test_cancel_creates_no_receipt(self):
        oid = make_order(1)
        flow.payment_canceled(db.get_payment_for_order(oid)["id"])
        self.assertEqual(db.summary()["receipts"], 0)

    def test_expense_and_refund(self):
        oid = make_order(1)
        confirm(oid)
        for bad in (0, -100):
            with self.assertRaises(db.FinanceError):
                db.add_expense(99, "delivery", bad, "неверно")
        self.assertIsNone(parse_positive_rubles("-1"))
        eid = db.add_expense(99, "delivery", 10000, "Курьер")
        self.assertEqual(db.summary()["result"], 70000)
        flow.start_refund(oid)
        self.assertEqual(db.summary()["refunds"], 0)
        worker.tick()
        s = db.summary()
        self.assertEqual((s["refunds"], s["cogs_refunded"], s["cashflow"], s["result"]),
                         (190000, 110000, -10000, -10000))
        with self.assertRaises(db.FinanceError):
            flow.start_refund(oid)
        db.cancel_expense(eid, 99)
        self.assertEqual(db.summary()["expenses"], 0)
        self.assertIn("expense_cancel", [r["type"] for r in db.list_operations()])

    def test_manual_stock_chain(self):
        config.DB_PATH = os.path.join(tempfile.mkdtemp(), "chain.db")
        db.init_db()
        clock = [1000.0]
        real = flow.lab.now
        flow.lab.now = lambda: clock[0]
        try:
            def state():
                r = flow.stock_overview()[0]
                return (r["on_hand"], r["reserved"], r["available"])
            seen = []
            flow.receive_stock(1, 10, 99, "a")
            seen.append(state())
            first = make_order(1, qty=3)
            seen.append(state())
            confirm(first)
            seen.append(state())
            make_order(1, qty=2)
            seen.append(state())
            clock[0] += config.RESERVATION_TTL
            flow.expire_due()
            seen.append(state())
            refund(first)
            seen.append(state())
        finally:
            flow.lab.now = real
        self.assertEqual(seen, [(10, 0, 10), (10, 3, 7), (7, 0, 7), (7, 2, 5), (7, 0, 7), (10, 0, 10)])

    def test_money_format(self):
        self.assertEqual(rub(190000), "1 900,00 ₽")
        self.assertEqual(parse_positive_rubles("100.50"), 10050)


if __name__ == "__main__":
    unittest.main()

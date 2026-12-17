"""Проверка API Mini App: python -m unittest test_api"""
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from urllib.parse import urlencode

import config  # noqa: E402
import db  # noqa: E402
import flow  # noqa: E402
from aiohttp.test_utils import AioHTTPTestCase  # noqa: E402
from web import create_app  # noqa: E402


TEST_TOKEN = "123456:TESTTOKEN"


def make_init_data(user_id, token=None, auth_date=None):
    token = token or TEST_TOKEN
    user = json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":"))
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAE",
        "user": user,
    }
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": digest})


class ApiTests(AioHTTPTestCase):
    async def get_application(self):
        config.DB_PATH = os.path.join(tempfile.mkdtemp(), "api.db")
        config.BOT_TOKEN = TEST_TOKEN
        config.MANAGER_IDS = {99}
        config.INITDATA_MAX_AGE = 86400
        db.init_db()
        db.upsert_user(1, "Аня")
        db.upsert_user(99, "Менеджер")
        flow.receive_stock(1, 5, 99, "init")
        return create_app()

    def headers(self, user_id=99, **kwargs):
        return {"X-Telegram-Init-Data": make_init_data(user_id, **kwargs)}

    async def test_unknown_route_is_404(self):
        resp = await self.client.get("/api/no-such-route")
        self.assertEqual(resp.status, 404)

    async def test_buyer_forbidden(self):
        resp = await self.client.get("/api/summary", headers=self.headers(1))
        self.assertEqual(resp.status, 403)

    async def test_bad_hash(self):
        resp = await self.client.get("/api/summary", headers={"X-Telegram-Init-Data": "user=1&hash=00"})
        self.assertEqual(resp.status, 401)

    async def test_stale_auth(self):
        resp = await self.client.get(
            "/api/summary",
            headers=self.headers(99, auth_date=int(time.time()) - 10**7),
        )
        self.assertEqual(resp.status, 401)

    async def test_expense_rejects_zero_and_fake_order_amount(self):
        resp = await self.client.post(
            "/api/expenses",
            headers=self.headers(),
            json={"category": "delivery", "amount": "0", "description": "нет"},
        )
        self.assertEqual(resp.status, 400)
        oid = flow.place_order(1, "k", "Аня", "Самовывоз", items={1: 1})["order_id"]
        pay = db.get_payment_for_order(oid)
        flow.payment_succeeded(pay["id"], pay["amount"], pay["currency"])
        # Сводка считается на сервере; сумма из тела заказа клиентом не принимается.
        s = await (await self.client.get("/api/summary", headers=self.headers())).json()
        self.assertEqual(s["summary"]["receipts"], 190000)

    async def test_manager_sees_same_order(self):
        oid = flow.place_order(1, "k", "Аня", "Самовывоз", items={1: 1})["order_id"]
        resp = await self.client.get("/api/orders", headers=self.headers(99))
        data = await resp.json()
        self.assertTrue(any(o["id"] == oid for o in data["orders"]))
        self.assertIsNone(db.get_order(oid, 2))


if __name__ == "__main__":
    unittest.main()

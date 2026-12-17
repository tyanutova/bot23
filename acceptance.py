"""13 сценариев приёмки на изолированном стенде.

Настоящие серверные процессы (serve.py), временные базы, HTTP. Боевая shop.db не затрагивается.
python acceptance.py [--repeat 5] [--buyers1 20] [--buyers10 50] [--report REPORT.md]
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode

import aiohttp

ROOT = os.path.dirname(os.path.abspath(__file__))
TOKEN, SECRET, MANAGER = "123456:TESTTOKEN", "test-provider-secret", 99


def init_data(user_id):
    fields = {"auth_date": str(int(time.time())), "user": json.dumps({"id": user_id, "first_name": "T"})}
    check = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(key, check.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stand:
    """Своя временная база и один-два серверных процесса."""

    def __init__(self, session, **env):
        self.session = session
        self.dir = tempfile.mkdtemp(prefix="shop-test-")
        self.db = os.path.join(self.dir, "test.db")
        self.clock = os.path.join(self.dir, "clock")
        self.env = dict(os.environ, DB_PATH=self.db, BOT_TOKEN=TOKEN, MANAGER_IDS=str(MANAGER),
                        SIM_PROVIDER_SECRET=SECRET, LAB_MODE="1", RESERVATION_TTL="120",
                        EXPIRY_INTERVAL="1", REFUND_DELAY="0", LAB_CLOCK_FILE="", FAULT_POINT="",
                        SIM_REFUND_FAULT="")
        self.env.update(env)
        self.procs, self.urls, self.n = [], [], 0

    async def start(self, count=1, **env):
        self.env.update(env)
        self.stop()
        for _ in range(count):
            port = free_port()
            log = open(os.path.join(self.dir, f"server-{port}.log"), "w")
            p = subprocess.Popen([sys.executable, "serve.py"], cwd=ROOT, stdout=log, stderr=log,
                                 env=dict(self.env, HTTP_PORT=str(port)))
            url = f"http://127.0.0.1:{port}"
            self.procs.append(p)
            for _ in range(100):
                try:
                    async with self.session.get(url + "/") as r:
                        if r.status == 200:
                            break
                except aiohttp.ClientError:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError("Сервер не запустился, см. " + log.name)
            self.urls.append(url)
        return self

    def stop(self):
        for p in self.procs:
            p.kill()
            p.wait()
        self.procs, self.urls = [], []

    def close(self):
        self.stop()
        shutil.rmtree(self.dir, ignore_errors=True)

    async def call(self, method, path, user=None, body=None, raw=None, headers=None):
        self.n += 1
        headers = dict(headers or {})
        if user:
            headers["X-Telegram-Init-Data"] = init_data(user)
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        url = self.urls[self.n % len(self.urls)]  # по очереди в разные процессы
        async with self.session.request(method, url + path, data=data, headers=headers) as r:
            try:
                return r.status, await r.json(content_type=None)
            except ValueError:
                return r.status, {}

    def sql(self, query, *params):
        c = sqlite3.connect(self.db, timeout=10)
        try:
            return c.execute(query, params).fetchall()
        finally:
            c.close()

    def one(self, query, *params):
        return self.sql(query, *params)[0][0]

    def stock(self, pid=1):
        h, r = self.sql("SELECT on_hand, reserved FROM stock WHERE product_id = ?", pid)[0]
        return f"{h}/{r}/{h - r}"

    async def receive(self, qty, pid=1, key=None):
        return await self.call("POST", "/api/stock/receipts", MANAGER,
                               {"product_id": pid, "quantity": qty, "key": key or f"k{pid}-{qty}"})

    async def checkout(self, user, qty=1, pid=1, key=None, items=None):
        items = items or [{"product_id": pid, "quantity": qty}]
        return await self.call("POST", "/api/buyer/orders", user,
                               {"request_key": key or f"u{user}-{self.n}", "items": items})

    async def event(self, order_id, status="succeeded"):
        pid, amount = self.sql("SELECT id, amount FROM payments WHERE order_id = ?", order_id)[0]
        raw = json.dumps({"payment_id": pid, "status": status, "amount": amount, "currency": "RUB"})
        sig = hmac.new(SECRET.encode(), raw.encode(), hashlib.sha256).hexdigest()
        return await self.call("POST", "/api/sim/events", raw=raw, headers={"X-Signature": sig})

    async def wait(self, condition, seconds=8):
        end = time.time() + seconds
        while time.time() < end:
            if condition():
                return True
            await asyncio.sleep(0.1)
        return False

    async def summary(self):
        _, data = await self.call("GET", "/api/summary", MANAGER)
        s = data["summary"]
        return (s["receipts"] // 100, s["refunds"] // 100, s["cashflow"] // 100,
                (s["cogs_paid"] - s["cogs_refunded"]) // 100, s["result"] // 100)

    def invariants(self):
        assert not self.sql("SELECT * FROM stock WHERE on_hand < 0 OR reserved < 0 OR reserved > on_hand")
        for pid, reserved in self.sql("SELECT product_id, reserved FROM stock"):
            active = self.one("SELECT COALESCE(SUM(i.quantity),0) FROM reservation_items i JOIN reservations r "
                              "ON r.id=i.reservation_id WHERE r.state='active' AND i.product_id=?", pid)
            assert reserved == active, f"reserved={reserved}, активных резервов={active}"
        for pid, h, r in self.sql("SELECT product_id, on_hand, reserved FROM stock"):
            log = self.sql("SELECT COALESCE(SUM(d_on_hand),0), COALESCE(SUM(d_reserved),0) "
                           "FROM stock_log WHERE product_id=?", pid)[0]
            assert log == (h, r), f"журнал {log} не сходится с остатком {(h, r)}"


async def barrier(calls):
    """Все клиенты ждут общий сигнал и стартуют одновременно."""
    start = asyncio.Event()

    async def client(call):
        await start.wait()
        return await call()

    tasks = [asyncio.create_task(client(c)) for c in calls]
    await asyncio.sleep(0.05)
    start.set()
    return await asyncio.gather(*tasks)


def check(actual, expected):
    assert actual == expected, f"ожидалось {expected}, получено {actual}"
    return str(actual)


# ---------- сценарии ----------
async def s01(st, a):
    await st.start()
    seen = []
    await st.receive(10); seen.append(st.stock())
    first = (await st.checkout(1, 3))[1]["order"]["id"]; seen.append(st.stock())
    await st.event(first); seen.append(st.stock())
    second = (await st.checkout(2, 2))[1]["order"]["id"]; seen.append(st.stock())
    c = sqlite3.connect(st.db); c.execute("UPDATE reservations SET expires_at=0 WHERE order_id=?", (second,)); c.commit(); c.close()
    assert await st.wait(lambda: st.stock() == "7/0/7"); seen.append(st.stock())
    await st.call("POST", f"/api/orders/{first}/refund/start", MANAGER)
    assert await st.wait(lambda: st.stock() == "10/0/10"); seen.append(st.stock())
    st.invariants()
    return check(" → ".join(seen), "10/0/10 → 10/3/7 → 7/0/7 → 7/2/5 → 7/0/7 → 10/0/10")


async def concurrent(st, stock, buyers):
    await st.start(2)
    await st.receive(stock)
    res = await barrier([lambda u=u: st.checkout(u, key=f"buyer-{u}") for u in range(1000, 1000 + buyers)])
    ok = sum(s == 200 for s, _ in res)
    short = sum(s == 409 and b.get("code") == "out_of_stock" for s, b in res)
    st.invariants()
    check(st.one("SELECT COUNT(*) FROM orders"), ok)
    return check((ok, short, buyers - ok - short, st.stock()),
                 (stock, buyers - stock, 0, f"{stock}/{stock}/0"))


async def s02(st, a):
    return "успех/нехватка/ошибки/склад = " + await concurrent(st, 1, a.buyers1)


async def s03(st, a):
    return "успех/нехватка/ошибки/склад = " + await concurrent(st, 10, a.buyers10)


async def s04(st, a):
    await st.start()
    await st.receive(3, pid=1)
    status, _ = await st.checkout(1, items=[{"product_id": 1, "quantity": 1}, {"product_id": 2, "quantity": 1}])
    st.invariants()
    return check((status, st.stock(1), st.one("SELECT COUNT(*) FROM orders"),
                  st.one("SELECT COUNT(*) FROM reservations")), (409, "3/0/3", 0, 0))


async def s05(st, a):
    await st.start(2)
    await st.receive(5)
    res = await barrier([lambda: st.checkout(1, key="same") for _ in range(8)])
    ids = {b["order"]["id"] for s, b in res if s == 200}
    changed, _ = await st.checkout(1, 2, key="same")
    st.invariants()
    return check((len(res), len(ids), st.one("SELECT COUNT(*) FROM reservations"), st.stock(), changed),
                 (8, 1, 1, "5/1/4", 409))


async def s06(st, a):
    await st.start(2)
    await st.receive(1)
    # цена 1 200 ₽ и себестоимость 700 ₽
    c = sqlite3.connect(st.db); c.execute("UPDATE products SET price=120000, cost=70000 WHERE id=1"); c.commit(); c.close()
    oid = (await st.checkout(1))[1]["order"]["id"]
    res = await barrier([lambda: st.event(oid) for _ in range(5)])
    await st.event(oid, "canceled")
    await st.event(oid, "pending")
    st.invariants()
    return check((sorted(b["result"] for _, b in res).count("sale"), st.stock(),
                  st.one("SELECT status FROM payments"), (await st.summary())),
                 (1, "0/0/0", "succeeded", (1200, 0, 1200, 700, 500)))


async def s07(st, a):
    await st.start()
    await st.receive(2)
    first = (await st.checkout(1))[1]["order"]["id"]
    second = (await st.checkout(2))[1]["order"]["id"]
    for _ in range(2):
        check((await st.call("POST", f"/api/buyer/orders/{first}/cancel", 1))[0], 200)
    c = sqlite3.connect(st.db); c.execute("UPDATE reservations SET expires_at=0 WHERE order_id=?", (second,)); c.commit(); c.close()
    assert await st.wait(lambda: st.stock() == "2/0/2")
    await asyncio.sleep(1.5)
    st.invariants()
    return check((st.stock(), st.one("SELECT COUNT(*) FROM stock_log WHERE kind='release'"),
                  st.one("SELECT COUNT(*) FROM finance_operations")), ("2/0/2", 2, 0))


async def s08(st, a):
    await st.start(2)
    await st.receive(1)
    # А: оплата против отмены до срока
    oid = (await st.checkout(1))[1]["order"]["id"]
    await barrier([lambda: st.event(oid), lambda: st.call("POST", f"/api/buyer/orders/{oid}/cancel", 1)])
    state = st.one("SELECT state FROM reservations WHERE order_id=?", oid)
    if state == "released":
        assert await st.wait(lambda: st.one("SELECT COUNT(*) FROM finance_operations WHERE type='refund'") == 1)
        check(st.stock(), "1/0/1")
    else:
        check((state, st.stock()), ("consumed", "0/0/0"))
    st.invariants()
    notes = [f"гонка с отменой: победил переход «{state}»"]
    # Б: граница срока с управляемыми часами
    for label, offset, expected in (("до срока", -0.001, "sale"), ("ровно в срок", 0, "late"), ("после", 1, "late")):
        t = Stand(st.session)
        t.env["LAB_CLOCK_FILE"] = t.clock
        try:
            open(t.clock, "w").write("1000")
            await t.start(2)
            await t.receive(1)
            o = (await t.checkout(1))[1]["order"]["id"]
            open(t.clock, "w").write(str(1120 + offset))
            _, body = await t.event(o)
            check(body["result"], expected)
            t.invariants()
            notes.append(f"{label}: {body['result']}")
        finally:
            t.close()
    # В: оплата и фоновое освобождение на границе
    t = Stand(st.session)
    t.env["LAB_CLOCK_FILE"] = t.clock
    try:
        open(t.clock, "w").write("1000")
        await t.start(2, EXPIRY_INTERVAL="0.05")
        await t.receive(1)
        o = (await t.checkout(1))[1]["order"]["id"]
        open(t.clock, "w").write("1120")
        await t.event(o)
        assert await t.wait(lambda: t.one("SELECT COUNT(*) FROM finance_operations WHERE type='refund'") == 1)
        check((t.stock(), t.one("SELECT COUNT(*) FROM stock_log WHERE kind='release'")), ("1/0/1", 1))
        t.invariants()
        notes.append("оплата + фоновое освобождение: одно освобождение, один возврат")
    finally:
        t.close()
    return "; ".join(notes)


async def late_scene(st, **env):
    """А резервирует, резерв освобождается, Б покупает последнюю единицу."""
    st.env["LAB_CLOCK_FILE"] = st.clock
    open(st.clock, "w").write("1000")
    await st.start(1, **env)
    await st.receive(1)
    c = sqlite3.connect(st.db); c.execute("UPDATE products SET price=120000, cost=70000 WHERE id=1"); c.commit(); c.close()
    first = (await st.checkout(1))[1]["order"]["id"]
    open(st.clock, "w").write("1121")
    assert await st.wait(lambda: st.stock() == "1/0/1")
    second = (await st.checkout(2))[1]["order"]["id"]
    await st.event(second)
    return first, second


async def s09(st, a):
    first, _ = await late_scene(st)
    await st.event(first)
    assert await st.wait(lambda: st.one("SELECT COUNT(*) FROM finance_operations WHERE type='refund'") == 1)
    await st.event(first)
    await asyncio.sleep(1.2)
    st.invariants()
    return check((st.one("SELECT status FROM orders WHERE id=?", first), st.stock(), (await st.summary())),
                 ("payment_conflict", "0/0/0", (2400, 1200, 1200, 700, 500)))


async def s10(st, a):
    await st.start(1, RESERVATION_TTL="2")
    await st.receive(1)
    await st.checkout(1)
    st.stop()
    await asyncio.sleep(2.3)
    check(st.stock(), "1/1/0")
    began = time.time()
    await st.start()
    assert await st.wait(lambda: st.stock() == "1/0/1", 2)
    took = time.time() - began
    await st.start()
    await asyncio.sleep(1.2)
    st.invariants()
    check((st.stock(), st.one("SELECT COUNT(*) FROM stock_log WHERE kind='release'")), ("1/0/1", 1))
    return f"освобождён через {took:.1f} с после запуска (интервал 1 с); повторный запуск ничего не изменил"


async def s11(st, a):
    first, _ = await late_scene(st, FAULT_POINT="after_late_payment")
    try:
        await st.event(first)
    except aiohttp.ClientError:
        pass
    check((st.procs[0].wait(timeout=5), st.one("SELECT state FROM refund_jobs"),
           st.one("SELECT COUNT(*) FROM finance_operations WHERE type='refund'")), (77, "refund_pending", 0))
    # первая попытка — временная ошибка, вторая — ответ потерян, дальше проверка состояния
    await st.start(1, FAULT_POINT="", SIM_REFUND_FAULT="error,lost")
    assert await st.wait(lambda: st.one("SELECT attempts FROM refund_jobs") >= 1)
    errors = []
    for _ in range(100):
        err, attempts, state = st.sql("SELECT last_error, attempts, state FROM refund_jobs")[0]
        if err and err not in errors:
            errors.append(err)
        if state == "refund_succeeded":
            break
        open(st.clock, "w").write(str(1121 + 2 * _ / 10))
        await asyncio.sleep(0.1)
    st.invariants()
    check((st.one("SELECT COUNT(*) FROM sim_provider_refunds"),
           st.one("SELECT COUNT(*) FROM finance_operations WHERE type='receipt' AND order_id=?", first),
           st.one("SELECT COUNT(*) FROM finance_operations WHERE type='refund'"), st.stock()),
          (1, 1, 1, "0/0/0"))
    return (f"ошибки: {len(errors)}, попыток: {st.one('SELECT attempts FROM refund_jobs')}; "
            "поступление 1, возврат у провайдера 1, в журнале 1, склад 0/0/0")


async def s12(st, a):
    await st.start()
    await st.receive(1)
    await st.start(1, FAULT_POINT="checkout_mid")
    try:
        await st.checkout(1, key="crash")
    except aiohttp.ClientError:
        pass
    check(st.procs[0].wait(timeout=5), 77)
    half = tuple(st.one(f"SELECT COUNT(*) FROM {t}") for t in ("orders", "reservations", "order_items"))
    check((half, st.stock()), ((0, 0, 0), "1/0/1"))
    await st.start(1, FAULT_POINT="")
    status, _ = await st.checkout(1, key="crash")
    st.invariants()
    check((status, st.stock()), (200, "1/1/0"))
    return f"после падения заказов/резервов/позиций {half}, склад 1/0/1; повтор: 200, 1/1/0"


async def s13(st, a):
    await st.start()
    await st.receive(2)
    oid = (await st.checkout(1))[1]["order"]["id"]
    before = (st.stock(), await st.summary(), st.sql("SELECT expires_at FROM reservations"))
    codes = [
        (await st.call("POST", "/api/stock/receipts", 2, {"product_id": 1, "quantity": 5, "key": "x"}))[0],
        (await st.call("GET", "/api/summary", 2))[0],
        (await st.call("POST", f"/api/buyer/orders/{oid}/cancel", 2))[0],
        (await st.call("POST", "/api/buyer/orders", 2, {"request_key": "y", "total": 1, "expires_at": 9e9,
                                                        "items": [{"product_id": 1, "quantity": 1}]}))[0],
        (await st.call("POST", "/api/sim/events", 2, {"payment_id": 1, "status": "succeeded",
                                                      "amount": 1, "currency": "RUB"}))[0],
    ]
    _, mine = await st.call("GET", "/api/buyer/orders", 2)
    check(mine["orders"], [])
    check((st.stock(), await st.summary(), st.sql("SELECT expires_at FROM reservations")), before)
    return "коды отказов " + check(codes, [403, 403, 404, 400, 403]) + "; чужие заказы не видны; данные не изменились"


SCENARIOS = [
    (s01, "Ручная цепочка склада", "шесть троек остатков", False),
    (s02, "20 покупателей на 1 единицу", "1 резерв, 19 отказов, 1/1/0", True),
    (s03, "50 покупателей на 10 единиц", "10 резервов, 40 отказов, 10/10/0", True),
    (s04, "Многотоварный откат", "отказ, А 3/0/3, резервов нет", False),
    (s05, "Повтор запроса с одним ключом", "один заказ; другой состав — 409", True),
    (s06, "Платёж 1 200 ₽ пять раз", "одна продажа, одно поступление, 0/0/0", True),
    (s07, "Двойная отмена и истечение", "по одному освобождению, поступлений нет", False),
    (s08, "Гонка оплаты/отмены/срока", "один исход; строго до срока — продажа", True),
    (s09, "Поздняя оплата", "поток 1 200 ₽, себестоимость 700 ₽, результат 500 ₽", True),
    (s10, "Перезапуск с резервом", "освобождение ≤ 2 интервалов", False),
    (s11, "Перезапуск с возвратом, потерянный ответ", "один возврат, товар не добавлен", True),
    (s12, "Падение внутри оформления", "откат, повтор работает", False),
    (s13, "Попытки покупателя изменить данные", "отказы, данные без изменений", False),
]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repeat", type=int, default=5, help="повторы конкурентных сценариев")
    ap.add_argument("--buyers1", type=int, default=20)
    ap.add_argument("--buyers10", type=int, default=50)
    ap.add_argument("--report", default="REPORT.md")
    a = ap.parse_args()
    lines = ["# Отчёт проверки", "",
             f"Дата: {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}. Python {sys.version.split()[0]}. "
             f"Команда: `python acceptance.py --repeat {a.repeat} --buyers1 {a.buyers1} --buyers10 {a.buyers10}`.",
             "Начальные данные: для каждого прогона новая временная база с каталогом из 6 товаров, остатки 0.", "",
             "| № | Сценарий | Ожидалось | Получено (последний прогон) | Прогонов | Итог |", "|---|---|---|---|---|---|"]
    failed = 0
    async with aiohttp.ClientSession() as session:
        for n, (fn, title, expected, repeated) in enumerate(SCENARIOS, 1):
            runs = a.repeat if repeated else 1
            got, ok = "", 0
            for _ in range(runs):
                st = Stand(session)
                try:
                    got = await fn(st, a)
                    ok += 1
                except Exception as e:
                    got = f"{type(e).__name__}: {e}"
                    break
                finally:
                    st.close()
            failed += ok != runs
            verdict = "пройден" if ok == runs else "ПРОВАЛЕН"
            print(f"{n:2}. {title}: {verdict} ({ok}/{runs}) — {got}", flush=True)
            lines.append(f"| {n} | {title} | {expected} | {got.replace('|', '/')} | {ok}/{runs} | {verdict} |")
    with open(os.path.join(ROOT, a.report), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

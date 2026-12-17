"""HTTP API Mini App и статическая страница кабинета. Доступ только после проверки initData."""
import hashlib
import hmac
import json
import logging
import secrets
from pathlib import Path

from aiohttp import web

import config
import db
import flow
import notify
from auth import AuthError, manager_from_init_data, user_from_init_data
from money import parse_positive_rubles, rub

MINIAPP_DIR = Path(__file__).parent / "miniapp"


def _init_data(request):
    header = request.headers.get("X-Telegram-Init-Data", "")
    if header:
        return header
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("tma "):
        return auth[4:]
    return request.query.get("initData", "")


def require_manager(request):
    return manager_from_init_data(_init_data(request))


def json_error(message, status=400):
    return web.json_response({"ok": False, "error": message}, status=status)


@web.middleware
async def error_middleware(request, handler):
    try:
        return await handler(request)
    except AuthError as e:
        return json_error(str(e), e.status)
    except db.FinanceError as e:
        status = {"not_found": 404, "key_conflict": 409, "busy": 503}.get(e.code, 400)
        return json_error(str(e), status)
    except web.HTTPException:
        raise
    except (ValueError, TypeError, KeyError, AttributeError):
        logging.warning("Неверный запрос %s", request.path, exc_info=True)
        return json_error("Неверный запрос")
    except Exception:
        logging.exception("API error")
        return json_error("Внутренняя ошибка сервера", 500)


def op_dict(row):
    return {
        "id": row["id"],
        "type": row["type"],
        "amount": row["amount"],
        "amount_text": rub(row["amount"]),
        "currency": row["currency"],
        "status": row["status"],
        "order_id": row["order_id"],
        "payment_id": row["payment_id"],
        "related_id": row["related_id"],
        "category": row["category"],
        "category_title": db.EXPENSE_CATEGORIES.get(row["category"] or "", row["category"]),
        "description": row["description"],
        "author_tg_id": row["author_tg_id"],
        "external_id": row["external_id"],
        "confirmed_at": row["confirmed_at"],
        "created_at": row["created_at"],
    }


async def api_me(request):
    uid = require_manager(request)
    return web.json_response({"ok": True, "user_id": uid, "role": "manager", "demo": True})


async def api_orders(request):
    require_manager(request)
    orders = []
    for o in db.list_all_orders():
        found = db.get_order(o["id"])
        pay = db.get_payment_for_order(o["id"])
        orders.append(db.order_to_dict(found[0], found[1], pay))
    return web.json_response({"ok": True, "orders": orders})


async def api_order(request):
    require_manager(request)
    oid = int(request.match_info["oid"])
    found = db.get_order(oid)
    if not found:
        return json_error("Заказ не найден", 404)
    pay = db.get_payment_for_order(oid)
    return web.json_response({"ok": True, "order": db.order_to_dict(found[0], found[1], pay)})


async def api_operations(request):
    require_manager(request)
    date_from = request.query.get("from") or None
    date_to = request.query.get("to") or None
    rows = db.list_operations(date_from, date_to)
    return web.json_response({"ok": True, "operations": [op_dict(r) for r in rows]})


async def api_summary(request):
    require_manager(request)
    date_from = request.query.get("from") or None
    date_to = request.query.get("to") or None
    s = db.summary(date_from, date_to)
    s["receipts_text"] = rub(s["receipts"])
    s["refunds_text"] = rub(s["refunds"])
    s["expenses_text"] = rub(s["expenses"])
    s["cogs_paid_text"] = rub(s["cogs_paid"])
    s["cogs_refunded_text"] = rub(s["cogs_refunded"])
    s["cashflow_text"] = rub(s["cashflow"])
    s["result_text"] = rub(s["result"])
    return web.json_response({"ok": True, "summary": s, "categories": db.EXPENSE_CATEGORIES})


async def api_expense(request):
    uid = require_manager(request)
    body = await request.json()
    amount = parse_positive_rubles(body.get("amount"))
    if amount is None:
        return json_error("Сумма расхода должна быть положительным числом")
    when = (body.get("date") or "").strip() or None
    if when and len(when) == 10:
        when = when + " 00:00:00"
    op_id = db.add_expense(uid, body.get("category"), amount, body.get("description"), when)
    return web.json_response({"ok": True, "id": op_id})


async def api_cancel_expense(request):
    uid = require_manager(request)
    db.cancel_expense(int(request.match_info["oid"]), uid)
    return web.json_response({"ok": True})


async def api_start_refund(request):
    require_manager(request)
    pay_id = flow.start_refund(int(request.match_info["oid"]))
    return web.json_response({"ok": True, "payment_id": pay_id, "status": "refund_pending"})


# ---------- склад (менеджер) ----------
async def api_stock(request):
    require_manager(request)
    return web.json_response({
        "ok": True,
        "stock": [dict(r) for r in flow.stock_overview()],
        "reservations": flow.active_reservations(),
        "log": flow.stock_log(),
        "refunds": flow.refund_jobs(),
    })


async def api_stock_receipt(request):
    uid = require_manager(request)
    body = await request.json()
    result = flow.receive_stock(body.get("product_id"), body.get("quantity"), uid, body.get("key"))
    return web.json_response({"ok": True, "result": result})


async def api_refund_retry(request):
    require_manager(request)
    flow.retry_refund_now(int(request.match_info["jid"]))
    return web.json_response({"ok": True})


# ---------- покупатель ----------
def buyer_order(order_id, user_id):
    found = db.get_order(order_id, user_id)
    if not found:
        return None
    order, items = found
    return {
        "id": order["id"], "status": order["status"], "total": order["total"],
        "seconds_left": flow.seconds_left(order_id),
        "items": [{"name": i["product_name"], "quantity": i["quantity"], "price": i["price"]} for i in items],
        "payment_id": db.get_payment_for_order(order_id)["id"] if db.get_payment_for_order(order_id) else None,
    }


async def api_buyer_orders(request):
    uid = user_from_init_data(_init_data(request))
    return web.json_response({"ok": True, "orders": [buyer_order(o["id"], uid) for o in db.user_orders(uid)]})


async def api_buyer_checkout(request):
    uid = user_from_init_data(_init_data(request))
    body = await request.json()
    # Сумму, цену и срок клиент передавать не может.
    if set(body) - {"request_key", "items", "name"}:
        return json_error("Лишние поля в запросе")
    items = {}
    for line in body["items"]:
        if line["product_id"] in items:
            return json_error("Товар указан дважды")
        items[line["product_id"]] = line["quantity"]
    name = str(body.get("name") or "Покупатель")[:50]
    result = flow.place_order(uid, body.get("request_key"), name, "Самовывоз из магазина", items=items)
    if result["order_id"] is None:
        return web.json_response({"ok": False, "error": result["error"], "code": "out_of_stock"}, status=409)
    return web.json_response({"ok": True, "order": buyer_order(result["order_id"], uid),
                              "replay": result["replay"]})


async def api_buyer_cancel(request):
    uid = user_from_init_data(_init_data(request))
    status = flow.cancel_order(int(request.match_info["oid"]), uid)
    return web.json_response({"ok": True, "status": status})


# ---------- события учебного провайдера ----------
def sign_event(secret, raw):
    return hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


async def api_sim_event(request):
    """Аналог webhook: принимается только с подписью сервера-провайдера."""
    if not config.SIM_PROVIDER_SECRET:
        raise web.HTTPNotFound()
    raw = await request.read()
    given = request.headers.get("X-Signature", "")
    if not secrets.compare_digest(given.encode(), sign_event(config.SIM_PROVIDER_SECRET, raw).encode()):
        return json_error("Неверная подпись события", 403)
    body = json.loads(raw)
    kind, pid = body["status"], int(body["payment_id"])
    if kind == "succeeded":
        result, order_id = flow.payment_succeeded(pid, body["amount"], body["currency"])
        await notify.payment(request.app.get("bot"), order_id, result)
    elif kind == "canceled":
        result = flow.payment_canceled(pid)
    elif kind == "pending":
        result = "ignored"
    else:
        return json_error("Неизвестное событие")
    return web.json_response({"ok": True, "result": result})


async def index(_request):
    return web.FileResponse(MINIAPP_DIR / "index.html")


def create_app(bot=None):
    app = web.Application(middlewares=[error_middleware])
    app["bot"] = bot
    app.router.add_get("/", index)
    app.router.add_get("/api/me", api_me)
    app.router.add_get("/api/orders", api_orders)
    app.router.add_get("/api/orders/{oid}", api_order)
    app.router.add_get("/api/operations", api_operations)
    app.router.add_get("/api/summary", api_summary)
    app.router.add_post("/api/expenses", api_expense)
    app.router.add_post("/api/expenses/{oid}/cancel", api_cancel_expense)
    app.router.add_post("/api/orders/{oid}/refund/start", api_start_refund)
    app.router.add_get("/api/stock", api_stock)
    app.router.add_post("/api/stock/receipts", api_stock_receipt)
    app.router.add_post("/api/refunds/{jid}/retry", api_refund_retry)
    app.router.add_get("/api/buyer/orders", api_buyer_orders)
    app.router.add_post("/api/buyer/orders", api_buyer_checkout)
    app.router.add_post("/api/buyer/orders/{oid}/cancel", api_buyer_cancel)
    app.router.add_post("/api/sim/events", api_sim_event)
    app.router.add_static("/static", MINIAPP_DIR, show_index=False)
    return app

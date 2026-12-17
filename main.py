"""Telegram-бот «Кубик и Фишка»: магазин, учебная оплата и кабинет менеджера."""
import asyncio
import logging
import secrets
from html import escape

from aiohttp import web
from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MenuButtonCommands,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

import db
import flow
import notify
import worker
from config import BOT_TOKEN, HTTP_HOST, HTTP_PORT, MANAGER_IDS, PUBLIC_BASE_URL, RESERVATION_TTL
from money import rub
from web import create_app

SHOP_NAME = "Кубик и Фишка"
DELIVERY = {
    "pickup": "Самовывоз из магазина",
    "courier": "Доставка курьером (детали уточнит менеджер)",
}
PAYMENT = "Учебный имитатор"

router = Router()


class Checkout(StatesGroup):
    name = State()
    delivery = State()


def kb(rows):
    buttons = []
    for row in rows:
        line = []
        for item in row:
            if len(item) == 3 and item[2] == "webapp":
                line.append(InlineKeyboardButton(text=item[0], web_app=WebAppInfo(url=item[1])))
            else:
                line.append(InlineKeyboardButton(text=item[0], callback_data=item[1]))
        buttons.append(line)
    return InlineKeyboardMarkup(inline_keyboard=buttons)


def esc(value):
    return escape(str(value))


def num(data, idx):
    try:
        return int(data.split(":")[idx])
    except (ValueError, IndexError):
        return None


def is_manager(user_id):
    return user_id in MANAGER_IDS


def mini_app_url():
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL + "/"
    return None


async def apply_menu_button(bot: Bot, user_id: int):
    url = mini_app_url()
    try:
        if is_manager(user_id) and url:
            await bot.set_chat_menu_button(
                chat_id=user_id,
                menu_button=MenuButtonWebApp(text="Кабинет", web_app=WebAppInfo(url=url)),
            )
        else:
            await bot.set_chat_menu_button(chat_id=user_id, menu_button=MenuButtonCommands())
    except Exception:
        logging.warning("Не удалось выставить кнопку меню для %s", user_id)


async def show(target, text, markup=None):
    if isinstance(target, CallbackQuery):
        try:
            await target.message.edit_text(text, reply_markup=markup)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                await target.message.answer(text, reply_markup=markup)
        await target.answer()
    else:
        await target.answer(text, reply_markup=markup)


def menu_rows(user_id):
    rows = [[("📚 Каталог", "catalog")], [("🛒 Корзина", "cart")], [("📦 Мои заказы", "orders")]]
    if is_manager(user_id):
        rows.append([("🧑‍💼 Панель менеджера", "m:home")])
        url = mini_app_url()
        if url:
            rows.append([("📊 Финансовый кабинет", url, "webapp")])
    return rows


def menu_screen(user_id):
    text = (
        f"<b>🎲 {SHOP_NAME}</b>\n"
        "Магазин настольных игр. Выберите игру, добавьте в корзину, оформите заказ "
        "и оплатите через <b>учебный имитатор</b> (деньги никуда не уходят).\n\n"
        "<i>Демонстрация без платёжного провайдера. Ассортимент вымышленный.</i>"
    )
    return text, kb(menu_rows(user_id))


def catalog_screen():
    products = db.list_products()
    if not products:
        return "Каталог пока пуст. Загляните позже.", kb([[("⬅ В меню", "menu")]])
    rows = []
    for p in products:
        free = flow.available(p["id"])
        stock = f"{free} шт." if free else "нет в наличии"
        rows.append([(f"{p['name']} — {rub(p['price'])} · {stock}", f"p:{p['id']}")])
    rows.append([("🛒 Корзина", "cart"), ("⬅ В меню", "menu")])
    return "<b>📚 Каталог</b>\nВыберите игру:", kb(rows)


def cart_screen(user_id):
    items, total = db.get_cart(user_id)
    if not items:
        return "🛒 Корзина пуста.", kb([[("📚 В каталог", "catalog")], [("⬅ В меню", "menu")]])
    lines = ["<b>🛒 Ваша корзина</b>", ""]
    rows = []
    for n, i in enumerate(items, 1):
        lines.append(
            f"{n}. {esc(i['name'])}\n    {i['quantity']} × {rub(i['price'])} = {rub(i['quantity'] * i['price'])}"
        )
        pid = i["product_id"]
        rows.append([("➖", f"qty:{pid}:-1"), (f"{i['quantity']} шт.", "noop"), ("➕", f"qty:{pid}:1"), ("❌", f"del:{pid}")])
    lines += ["", f"<b>Итого: {rub(total)}</b>"]
    rows.append([("✅ Оформить заказ", "checkout")])
    rows.append([("📚 Каталог", "catalog"), ("⬅ В меню", "menu")])
    return "\n".join(lines), kb(rows)


def pay_status(order_id):
    pay = db.get_payment_for_order(order_id)
    return pay["status"] if pay else None


def order_text(order, items, for_manager=False):
    status = db.STATUSES.get(order["status"], order["status"])
    lines = [f"<b>Заказ № {order['id']}</b>", f"Статус: <b>{status}</b>", f"Создан: {order['created_at']} (UTC)", ""]
    cogs = 0
    for i in items:
        line = f"• {esc(i['product_name'])} — {i['quantity']} × {rub(i['price'])}"
        if for_manager:
            line += f" (себест. {rub(i['cost'])})"
            cogs += i["cost"] * i["quantity"]
        lines.append(line)
    lines += [
        "",
        f"<b>Итого: {rub(order['total'])}</b>",
        f"Имя: {esc(order['customer_name'])}",
        f"Получение: {esc(order['delivery'])}",
        f"Расчёт: {esc(order['payment'])}",
    ]
    if order["status"] == "awaiting_payment":
        lines.append(f"⏳ Резерв действует ещё <b>{flow.seconds_left(order['id'])} с</b>. "
                     "Оплата должна подтвердиться до конца срока, иначе деньги вернутся.")
    if order["status"] == "payment_conflict":
        done = pay_status(order["id"]) == "refund_succeeded"
        lines.append("Резерв закончился, " + ("деньги возвращены." if done else "оформляется возврат."))
        if for_manager:
            lines.append("Конфликт: оплата подтверждена после освобождения резерва или по истечении срока.")
    if for_manager:
        lines.append(f"Себестоимость состава: {rub(cogs)}")
    pay = db.get_payment_for_order(order["id"])
    if pay:
        lines.append(
            f"Платёж № {pay['id']}: {db.PAYMENT_STATUSES.get(pay['status'], pay['status'])} · {rub(pay['amount'])}"
        )
        if pay["provider"] == db.PROVIDER_SIMULATOR:
            lines.append("<i>Демонстрация без платёжного провайдера</i>")
    return "\n".join(lines)


def buyer_order_keyboard(order):
    rows = []
    if order["status"] == "awaiting_payment":
        rows.append([("💳 Оплатить (учебный имитатор)", f"pay:{order['id']}")])
        rows.append([("🔄 Обновить время", f"o:{order['id']}"), ("✖ Отменить заказ", f"ocancel:{order['id']}")])
    rows.append([("⬅ К заказам", "orders")])
    return kb(rows)


def manager_home_screen():
    s = db.summary()
    text = (
        "<b>🧑‍💼 Панель менеджера</b>\n\n"
        f"Денежный поток (всё время): <b>{rub(s['cashflow'])}</b>\n"
        f"Учебный результат: <b>{rub(s['result'])}</b>\n"
        "<i>Точные цифры — команда /summary и Mini App.</i>"
    )
    rows = [[("📦 Заказы в работе", "m:new")]]
    url = mini_app_url()
    if url:
        rows.append([("📊 Финансовый кабинет", url, "webapp")])
    rows.append([("⬅ В меню", "menu")])
    return text, kb(rows)


def format_summary(s):
    period = "всё время"
    if s["date_from"] or s["date_to"]:
        period = f"{s['date_from'] or '…'} — {s['date_to'] or '…'}"
    return (
        f"<b>Сводка · {period}</b>\n"
        "<i>Демонстрация без платёжного провайдера. Считаем по дате подтверждения операции.</i>\n\n"
        f"Поступления: {rub(s['receipts'])}\n"
        f"Возвраты: {rub(s['refunds'])}\n"
        f"Расходы (доставка, реклама…): {rub(s['expenses'])}\n"
        f"Себестоимость оплаченных: {rub(s['cogs_paid'])}\n"
        f"Себестоимость возвращённых: {rub(s['cogs_refunded'])}\n\n"
        f"<b>Денежный поток</b> = поступления − возвраты − расходы\n"
        f"= {rub(s['cashflow'])}\n\n"
        f"<b>Учебный результат</b> = поступления − возвраты − себестоимость оплаченных "
        f"+ себестоимость возвращённых − расходы\n"
        f"= {rub(s['result'])}\n\n"
        "<i>Поздняя оплата видна в поступлениях, пока возврат не подтверждён; себестоимость по ней не считается.</i>"
    )


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    db.upsert_user(message.from_user.id, message.from_user.full_name)
    await apply_menu_button(message.bot, message.from_user.id)
    await show(message, *menu_screen(message.from_user.id))


@router.callback_query(F.data == "menu")
async def cb_menu(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    db.upsert_user(cb.from_user.id, cb.from_user.full_name)
    await show(cb, *menu_screen(cb.from_user.id))


@router.callback_query(F.data == "noop")
async def cb_noop(cb: CallbackQuery):
    await cb.answer()


@router.callback_query(F.data == "catalog")
async def cb_catalog(cb: CallbackQuery):
    await show(cb, *catalog_screen())


@router.callback_query(F.data.startswith("p:"))
async def cb_product(cb: CallbackQuery):
    pid = num(cb.data, 1)
    p = db.get_product(pid) if pid is not None else None
    if not p or not p["available"]:
        await cb.answer("Эта позиция больше недоступна", show_alert=True)
        return
    text = f"<b>{esc(p['name'])}</b>\n\n{esc(p['description'])}\n\n<b>Цена: {rub(p['price'])}</b>"
    free = flow.available(pid)
    text += f"\nДоступно: {free} шт." if free else "\n<b>Нет в наличии</b>"
    await show(cb, text, kb([
        [("🛒 В корзину", f"add:{pid}")],
        [("🛒 Открыть корзину", "cart"), ("⬅ К каталогу", "catalog")],
    ]))


@router.callback_query(F.data.startswith("add:"))
async def cb_add(cb: CallbackQuery):
    pid = num(cb.data, 1)
    db.upsert_user(cb.from_user.id, cb.from_user.full_name)
    if pid is None or not db.cart_add(cb.from_user.id, pid):
        await cb.answer("Эта позиция больше недоступна", show_alert=True)
        return
    await cb.answer("Добавлено в корзину ✅")


@router.callback_query(F.data == "cart")
async def cb_cart(cb: CallbackQuery):
    await show(cb, *cart_screen(cb.from_user.id))


@router.callback_query(F.data.startswith("qty:"))
async def cb_qty(cb: CallbackQuery):
    pid, delta = num(cb.data, 1), num(cb.data, 2)
    if pid is None or delta not in (-1, 1):
        await cb.answer("Кнопка устарела", show_alert=True)
        return
    if db.cart_change(cb.from_user.id, pid, delta) is None:
        await cb.answer("Количество должно быть от 1 до 99. Чтобы убрать позицию, нажмите ❌", show_alert=True)
        return
    await show(cb, *cart_screen(cb.from_user.id))


@router.callback_query(F.data.startswith("del:"))
async def cb_del(cb: CallbackQuery):
    pid = num(cb.data, 1)
    if pid is not None:
        db.cart_remove(cb.from_user.id, pid)
    await show(cb, *cart_screen(cb.from_user.id))


@router.callback_query(F.data == "checkout")
async def cb_checkout(cb: CallbackQuery, state: FSMContext):
    items, _ = db.get_cart(cb.from_user.id)
    if not items:
        await cb.answer("Корзина пуста — нечего оформлять", show_alert=True)
        await show(cb, *cart_screen(cb.from_user.id))
        return
    await state.clear()
    await state.set_state(Checkout.name)
    await cb.message.answer(
        "Как к вам обращаться? Напишите имя или псевдоним (2–50 символов).",
        reply_markup=kb([[("Отмена", "cancel")]]),
    )
    await cb.answer()


@router.message(Checkout.name)
async def got_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not 2 <= len(name) <= 50:
        await message.answer("Введите имя или псевдоним длиной от 2 до 50 символов.")
        return
    await state.update_data(name=name)
    await state.set_state(Checkout.delivery)
    await message.answer("Выберите способ получения:", reply_markup=kb([
        [(DELIVERY["pickup"], "dlv:pickup")],
        [(DELIVERY["courier"], "dlv:courier")],
        [("Отмена", "cancel")],
    ]))


@router.callback_query(F.data.startswith("dlv:"))
async def got_delivery(cb: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    key = cb.data.split(":", 1)[1]
    if not data.get("name") or key not in DELIVERY:
        await cb.answer("Окно оформления устарело. Начните заново из корзины.", show_alert=True)
        return
    items, total = db.get_cart(cb.from_user.id)
    if not items:
        await state.clear()
        await cb.answer("Корзина пуста — нечего оформлять", show_alert=True)
        return
    await state.update_data(delivery=key)
    lines = ["<b>Проверьте заказ</b>", ""]
    for i in items:
        lines.append(f"• {esc(i['name'])} — {i['quantity']} × {rub(i['price'])}")
    lines += [
        "",
        f"<b>Итого: {rub(total)}</b>",
        f"Имя: {esc(data['name'])}",
        f"Получение: {DELIVERY[key]}",
        f"Расчёт: {PAYMENT} (пока заказ не входит в поступления)",
    ]
    lines.append(f"Товар будет зарезервирован на {RESERVATION_TTL} секунд.")
    request_key = secrets.token_hex(8)  # новая покупка — новый ключ, повтор — тот же
    await state.update_data(items={i["product_id"]: i["quantity"] for i in items})
    await show(cb, "\n".join(lines),
               kb([[("✅ Подтвердить заказ", f"confirm:{request_key}")], [("Отмена", "cancel")]]))


@router.callback_query(F.data.startswith("confirm:"))
async def cb_confirm(cb: CallbackQuery, state: FSMContext):
    request_key = cb.data.split(":", 1)[1]
    data = await state.get_data()
    name, key, items = data.get("name"), data.get("delivery"), data.get("items")
    old = db.query("SELECT order_id, error FROM checkout_requests WHERE user_id = ? AND request_key = ?",
                   (cb.from_user.id, request_key))
    if old:
        result = {"order_id": old[0]["order_id"], "error": old[0]["error"], "replay": True}
    elif not name or key not in DELIVERY or not items:
        await cb.answer("Окно оформления устарело. Начните заново из корзины.", show_alert=True)
        return
    else:
        try:
            result = flow.place_order(cb.from_user.id, request_key, name, DELIVERY[key],
                                      items={int(p): q for p, q in items.items()}, payment=PAYMENT)
        except db.FinanceError as e:
            await show(cb, esc(e), kb([[("🔁 Повторить", cb.data)], [("🛒 Корзина", "cart")]]))
            return
    if result["order_id"] is None:
        await show(cb, esc(result["error"]), kb([[("🛒 Корзина", "cart")], [("📚 Каталог", "catalog")]]))
        return
    await state.clear()
    order, rows = db.get_order(result["order_id"], cb.from_user.id)
    title = "Этот заказ уже оформлен." if result["replay"] else "✅ <b>Заказ оформлен, товар зарезервирован.</b>"
    await show(cb, title + "\n\n" + order_text(order, rows), buyer_order_keyboard(order))
    if not result["replay"]:
        for manager_id in MANAGER_IDS:
            try:
                await cb.bot.send_message(
                    manager_id,
                    f"🔔 Новый заказ № {order['id']} на {rub(order['total'])} (резерв, в поступления не входит).")
            except Exception:
                logging.warning("Не удалось уведомить менеджера %s", manager_id)


@router.callback_query(F.data.startswith("ocancel:"))
async def cb_order_cancel(cb: CallbackQuery):
    oid = num(cb.data, 1)
    try:
        flow.cancel_order(oid, cb.from_user.id)
    except db.FinanceError as e:
        await cb.answer(str(e), show_alert=True)
        return
    order, items = db.get_order(oid, cb.from_user.id)
    await show(cb, order_text(order, items), buyer_order_keyboard(order))


@router.callback_query(F.data == "cancel")
async def cb_cancel(cb: CallbackQuery, state: FSMContext):
    await state.clear()
    await show(cb, *cart_screen(cb.from_user.id))


@router.callback_query(F.data == "orders")
async def cb_orders(cb: CallbackQuery):
    orders = db.user_orders(cb.from_user.id)
    if not orders:
        await show(cb, "У вас пока нет заказов.", kb([[("📚 В каталог", "catalog")], [("⬅ В меню", "menu")]]))
        return
    rows = [
        [(f"№ {o['id']} · {db.STATUSES.get(o['status'], o['status'])} · {rub(o['total'])}", f"o:{o['id']}")]
        for o in orders[:20]
    ]
    rows.append([("⬅ В меню", "menu")])
    await show(cb, "<b>📦 Мои заказы</b>", kb(rows))


@router.callback_query(F.data.startswith("o:"))
async def cb_order(cb: CallbackQuery):
    oid = num(cb.data, 1)
    found = db.get_order(oid, cb.from_user.id) if oid is not None else None
    if not found:
        await cb.answer("Заказ не найден", show_alert=True)
        return
    order, items = found
    await show(cb, order_text(order, items), buyer_order_keyboard(order))


@router.callback_query(F.data.startswith("pay:"))
async def cb_pay(cb: CallbackQuery):
    oid = num(cb.data, 1)
    found = db.get_order(oid, cb.from_user.id) if oid is not None else None
    if not found:
        await cb.answer("Заказ не найден", show_alert=True)
        return
    order, items = found
    try:
        payment_id = flow.retry_payment(oid, cb.from_user.id)
    except db.FinanceError as e:
        await cb.answer(str(e), show_alert=True)
        return
    pay = db.get_payment(payment_id)
    text = (
        f"<b>Учебная оплата заказа № {order['id']}</b>\n"
        "<b>Демонстрация без платёжного провайдера</b>\n\n"
        f"Сумма счёта берётся из заказа: <b>{rub(pay['amount'])}</b> {pay['currency']}\n"
        f"Платёж № {pay['id']}. Осталось времени: {flow.seconds_left(oid)} с.\n\n"
        "Подтверждение после окончания резерва считается поздним: деньги будут возвращены. "
        "Чтобы показать это на защите, нажмите «успешную оплату» после истечения срока."
    )
    await show(cb, text, kb([
        [("✅ Имитировать успешную оплату", f"sim:ok:{payment_id}")],
        [("❌ Имитировать отмену платежа", f"sim:no:{payment_id}")],
        [("⬅ К заказу", f"o:{oid}")],
    ]))


@router.callback_query(F.data.startswith("sim:"))
async def cb_sim(cb: CallbackQuery):
    parts = cb.data.split(":")
    pid = num(cb.data, 2)
    pay = db.get_payment(pid) if pid is not None else None
    if len(parts) != 3 or parts[1] not in ("ok", "no") or not pay:
        await cb.answer("Кнопка устарела", show_alert=True)
        return
    if not db.get_order(pay["order_id"], cb.from_user.id):
        await cb.answer("Это не ваш заказ", show_alert=True)
        return
    try:
        if parts[1] == "no":
            flow.payment_canceled(pid)
            result, note = "cancel", "Попытка оплаты отменена, поступление не создано."
        else:
            result, _ = flow.payment_succeeded(pid, pay["amount"], pay["currency"])
            note = {"sale": "✅ Оплата подтверждена.",
                    "late": "Резерв закончился, оформляется возврат.",
                    "already": "Платёж уже учтён — второе поступление не создано."}[result]
    except db.FinanceError as e:
        await cb.answer(str(e), show_alert=True)
        return
    order, items = db.get_order(pay["order_id"], cb.from_user.id)
    await show(cb, note + "\n\n" + order_text(order, items), buyer_order_keyboard(order))
    await notify.payment(cb.bot, order["id"], result)


@router.message(Command("summary"))
async def cmd_summary(message: Message):
    if not is_manager(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    await message.answer(format_summary(db.summary()))


@router.message(Command("manager"))
async def cmd_manager(message: Message):
    if not is_manager(message.from_user.id):
        await message.answer("Нет доступа.")
        return
    await show(message, *manager_home_screen())


def manager_list_screen():
    orders = db.new_orders()
    if not orders:
        return "Заказов в работе нет.", kb([[("🔄 Обновить", "m:new")], [("⬅ К панели", "m:home")]])
    rows = [
        [(
            f"№ {o['id']} · {db.STATUSES.get(o['status'], o['status'])} · {rub(o['total'])}",
            f"m:o:{o['id']}",
        )]
        for o in orders
    ]
    rows.append([("🔄 Обновить", "m:new"), ("⬅ К панели", "m:home")])
    return "<b>🧑‍💼 Заказы в работе</b>", kb(rows)


@router.callback_query(F.data.startswith("m:"))
async def cb_manager(cb: CallbackQuery):
    if not is_manager(cb.from_user.id):
        await cb.answer("Нет доступа", show_alert=True)
        return
    parts = cb.data.split(":")
    if parts[1] == "home":
        await show(cb, *manager_home_screen())
    elif parts[1] == "new":
        await show(cb, *manager_list_screen())
    elif parts[1] == "o" and num(cb.data, 2) is not None:
        found = db.get_order(num(cb.data, 2))
        if not found:
            await cb.answer("Заказ не найден", show_alert=True)
            return
        order, items = found
        rows = []
        if order["status"] in ("paid", "ready"):
            for key, title in db.FULFILLMENT_STATUSES.items():
                if key != order["status"] and key != "cancelled":
                    rows.append([(f"→ {title}", f"m:s:{order['id']}:{key}")])
        rows.append([("⬅ К заказам", "m:new")])
        await show(cb, order_text(order, items, for_manager=True) + f"\nID покупателя: {order['user_id']}", kb(rows))
    elif parts[1] == "s" and num(cb.data, 2) is not None and len(parts) == 4:
        oid, status = num(cb.data, 2), parts[3]
        buyer = db.set_status(oid, status)
        if buyer is None:
            await cb.answer("Не удалось сменить статус", show_alert=True)
            return
        await cb.answer(f"Статус: {db.STATUSES[status]}")
        order, items = db.get_order(oid)
        rows = []
        if order["status"] in ("paid", "ready"):
            for key, title in db.FULFILLMENT_STATUSES.items():
                if key != status and key != "cancelled":
                    rows.append([(f"→ {title}", f"m:s:{oid}:{key}")])
        rows.append([("⬅ К заказам", "m:new")])
        await show(cb, order_text(order, items, for_manager=True) + f"\nID покупателя: {order['user_id']}", kb(rows))
        try:
            await cb.bot.send_message(buyer, f"Статус заказа № {oid} изменён: <b>{db.STATUSES[status]}</b>")
        except Exception:
            logging.warning("Не удалось уведомить покупателя %s", buyer)
    else:
        await cb.answer("Кнопка устарела", show_alert=True)


@router.message()
async def fallback(message: Message):
    await show(message, "Не понял сообщение. Пользуйтесь кнопками меню 👇", menu_screen(message.from_user.id)[1])


async def main():
    logging.basicConfig(level=logging.INFO)
    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN. Скопируйте .env.example в .env и впишите токен от @BotFather.")
    db.init_db()
    bot = Bot(BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(router)

    app = create_app(bot)
    flow.expire_due()  # проверка сразу после перезапуска
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, HTTP_HOST, HTTP_PORT)
    await site.start()
    logging.info("Mini App / API: http://%s:%s  PUBLIC_BASE_URL=%s", HTTP_HOST, HTTP_PORT, PUBLIC_BASE_URL or "(не задан)")

    async def on_refund(order_id):
        await notify.refund(bot, order_id)

    background = asyncio.create_task(worker.run(on_refund))
    try:
        await dp.start_polling(bot)
    finally:
        background.cancel()
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())

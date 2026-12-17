"""Уведомления после фиксации транзакции. Ошибка Telegram не отменяет операцию."""
import logging

import config
import db
from money import rub


async def _send(bot, chat_id, text):
    if not bot:
        return
    try:
        await bot.send_message(chat_id, text)
    except Exception:
        logging.warning("Не удалось отправить уведомление %s", chat_id)


async def payment(bot, order_id, result):
    if result not in ("sale", "late"):
        return
    order, _ = db.get_order(order_id)
    if result == "sale":
        text = f"💰 Заказ № {order_id} оплачен: {rub(order['total'])}. Откройте кабинет или /summary."
    else:
        text = (f"⚠️ Заказ № {order_id}: оплата {rub(order['total'])} пришла после окончания резерва. "
                "Товар не продан, запущен полный возврат.")
        await _send(bot, order["user_id"], f"Заказ № {order_id}: резерв закончился, оформляется возврат.")
    for manager_id in config.MANAGER_IDS:
        await _send(bot, manager_id, text)


async def refund(bot, order_id):
    order, _ = db.get_order(order_id)
    await _send(bot, order["user_id"], f"По заказу № {order_id} выполнен полный учебный возврат.")
    for manager_id in config.MANAGER_IDS:
        await _send(bot, manager_id, f"↩️ Возврат по заказу № {order_id} подтверждён: {rub(order['total'])}.")

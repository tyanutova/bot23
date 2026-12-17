"""Фоновая обработка: просроченные резервы и задания возврата. Состояние хранится в базе."""
import asyncio
import logging

import config
import db
import flow
import provider


def process_refunds():
    """Возвращает id заказов, по которым возврат только что подтверждён."""
    done = []
    for job in flow.take_due_refunds():
        try:
            # Сначала выясняем, не создан ли возврат раньше (ответ мог потеряться).
            if not provider.get_refund(job["operation_key"]):
                amount = db.get_payment(job["payment_id"])["amount"]
                provider.create_refund(job["operation_key"], amount, job["attempts"])
            if flow.refund_confirmed(job["id"]) == "created":
                done.append(job["order_id"])
        except Exception as e:  # ошибка сохраняется, попытка повторится
            logging.warning("Возврат по заказу %s: %s", job["order_id"], e)
            flow.refund_failed(job["id"], e)
    return done


def tick():
    flow.expire_due()
    return process_refunds()


async def run(on_refund=None):
    while True:
        try:
            for order_id in tick():
                if on_refund:
                    await on_refund(order_id)
        except Exception:
            logging.exception("Фоновая задача")
        await asyncio.sleep(config.EXPIRY_INTERVAL)

"""Учебный «внешний провайдер» возвратов: своя таблица, вызывается вне транзакций магазина."""
import config
from db import query, tx


class ProviderError(Exception):
    pass


def get_refund(operation_key):
    rows = query("SELECT * FROM sim_provider_refunds WHERE operation_key = ?", (operation_key,))
    return rows[0] if rows else None


def create_refund(operation_key, amount, attempt):
    faults = config.SIM_REFUND_FAULT.split(",") if config.LAB_MODE and config.SIM_REFUND_FAULT else []
    fault = faults[attempt - 1] if attempt <= len(faults) else ""
    if fault == "error":
        raise ProviderError("Провайдер временно недоступен")
    with tx() as c:  # ключ уникален: повтор не создаёт второй возврат
        c.execute("INSERT OR IGNORE INTO sim_provider_refunds(operation_key, amount) VALUES (?, ?)",
                  (operation_key, amount))
    if fault == "lost":
        raise ProviderError("Ответ провайдера потерян (тайм-аут)")

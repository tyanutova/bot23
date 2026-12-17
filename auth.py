"""Проверка Telegram Mini App initData. Токен берётся только из конфигурации сервера."""
import time
from datetime import datetime, timezone

from aiogram.utils.web_app import safe_parse_webapp_init_data

import config


class AuthError(Exception):
    def __init__(self, message, status=401):
        super().__init__(message)
        self.status = status


def user_from_init_data(init_data):
    if not init_data or not str(init_data).strip():
        raise AuthError("Нет данных авторизации Telegram")
    if not config.BOT_TOKEN:
        raise AuthError("Сервер не настроен", 500)
    try:
        parsed = safe_parse_webapp_init_data(config.BOT_TOKEN, init_data)
    except ValueError:
        raise AuthError("Недействительные данные авторизации Mini App")
    auth_date = parsed.auth_date
    if isinstance(auth_date, datetime):
        ts = auth_date.replace(tzinfo=timezone.utc).timestamp() if auth_date.tzinfo is None else auth_date.timestamp()
    else:
        ts = int(auth_date)
    if time.time() - ts > config.INITDATA_MAX_AGE or ts > time.time() + 60:
        raise AuthError("Данные авторизации Mini App устарели. Закройте кабинет и откройте снова.")
    user = parsed.user
    if user is None:
        raise AuthError("В initData нет пользователя")
    return user.id


def manager_from_init_data(init_data):
    user_id = user_from_init_data(init_data)
    if user_id not in config.MANAGER_IDS:
        raise AuthError("Нет доступа к кабинету менеджера", 403)
    return user_id

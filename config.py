import os

from dotenv import load_dotenv

load_dotenv()  # читает файл .env рядом с проектом

BOT_TOKEN = os.getenv("BOT_TOKEN")
DB_PATH = os.getenv("DB_PATH", "shop.db")
# Менеджеры задаются списком Telegram ID через запятую: MANAGER_IDS=123456,789012
MANAGER_IDS = {
    int(x) for x in os.getenv("MANAGER_IDS", "").replace(" ", "").split(",") if x.isdigit()
}
# Публичный HTTPS-адрес Mini App (ngrok / cloudflared). Локально API слушает HTTP_HOST:HTTP_PORT.
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").rstrip("/")
HTTP_HOST = os.getenv("HTTP_HOST", "0.0.0.0")
HTTP_PORT = int(os.getenv("HTTP_PORT", "8080"))
# Срок жизни Telegram.WebApp.initData, секунды (по умолчанию 24 часа)
INITDATA_MAX_AGE = int(os.getenv("INITDATA_MAX_AGE", "86400"))

# --- Склад и резервы ---
RESERVATION_TTL = int(os.getenv("RESERVATION_TTL", "120"))  # срок резерва, секунды
EXPIRY_INTERVAL = float(os.getenv("EXPIRY_INTERVAL", "5"))  # период фоновой задачи
REFUND_DELAY = float(os.getenv("REFUND_DELAY", "10"))  # пауза перед ручным возвратом
# Секрет подписи событий имитатора по HTTP. Пусто — HTTP-приём событий выключен.
SIM_PROVIDER_SECRET = os.getenv("SIM_PROVIDER_SECRET", "")

# --- Только учебный стенд ---
LAB_MODE = os.getenv("LAB_MODE") == "1"
LAB_CLOCK_FILE = os.getenv("LAB_CLOCK_FILE", "")
FAULT_POINT = os.getenv("FAULT_POINT", "")  # checkout_mid | after_late_payment
# Ошибки возврата по номеру попытки: "error,lost" (временная ошибка, затем потерянный ответ)
SIM_REFUND_FAULT = os.getenv("SIM_REFUND_FAULT", "")

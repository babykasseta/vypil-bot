import os
from dotenv import load_dotenv

load_dotenv()

# TELEGRAM_TOKEN — локально/на VPS; BOT_TOKEN / TELEGRAM_BOT_TOKEN — на Bothost и других PaaS
TELEGRAM_TOKEN = (
    os.getenv("TELEGRAM_TOKEN")
    or os.getenv("BOT_TOKEN")
    or os.getenv("TELEGRAM_BOT_TOKEN")
    or ""
).strip()
# Необязательно: адрес Bot API (например, для локального сервера Bot API).
# Должен заканчиваться на /bot, например http://127.0.0.1:8081/bot
TELEGRAM_API_BASE_URL = os.getenv("TELEGRAM_API_BASE_URL", "").strip()

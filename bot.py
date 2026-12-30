import html
import logging
import os
import re
import sqlite3
import threading
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ConversationHandler,
    MessageHandler,
    filters,
)

from config import TELEGRAM_API_BASE_URL, TELEGRAM_TOKEN

logger = logging.getLogger(__name__)

HTML = "HTML"
DEFAULT_TZ_OFFSET = 3

ENTER_NAME, ENTER_DOSE, ENTER_TIMES, ENTER_DAYS = range(4)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def resolve_db_path() -> str:
    """PILLS_DB_PATH → DATA_DIR (Bothost: /app/data) → pills.db рядом с bot.py."""
    explicit = os.environ.get("PILLS_DB_PATH")
    if explicit:
        return explicit
    data_dir = os.environ.get("DATA_DIR")
    if data_dir:
        return os.path.join(data_dir, "pills.db")
    return os.path.join(BASE_DIR, "pills.db")


DB_PATH = resolve_db_path()

MENU_ADD = "➕ Добавить таблетку"
MENU_LIST = "📋 Мои таблетки"
MENU_TOOK = "✅ Выпил"
MENU_DELETE = "🗑 Удалить"
MENU_TZ = "🌍 Часовой пояс"
MENU_BUTTONS = {MENU_ADD, MENU_LIST, MENU_TOOK, MENU_DELETE, MENU_TZ}

# Популярные часовые пояса России и СНГ
TIMEZONES = {
    "🏙 Калининград (UTC+2)": 2,
    "🏙 Москва (UTC+3)": 3,
    "🏙 Самара (UTC+4)": 4,
    "🏙 Екатеринбург (UTC+5)": 5,
    "🏙 Омск (UTC+6)": 6,
    "🏙 Томск / Красноярск (UTC+7)": 7,
    "🏙 Иркутск (UTC+8)": 8,
    "🏙 Якутск (UTC+9)": 9,
    "🏙 Владивосток (UTC+10)": 10,
    "🏙 Магадан (UTC+11)": 11,
    "🏙 Камчатка (UTC+12)": 12,
}


# ── Keep-alive HTTP-сервер (для хостингов, которым нужен открытый порт) ───────

class KeepAliveHandler(BaseHTTPRequestHandler):
    def _respond(self, with_body: bool = True):
        body = b"Bot is alive!"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def do_GET(self):
        self._respond()

    def do_HEAD(self):
        self._respond(with_body=False)

    def log_message(self, format, *args):
        pass


def keep_alive():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


# ── База данных ───────────────────────────────────────────────────────────────

PILL_COLUMNS = "id, user_id, name, dose, times, days_total, days_left, active, created_at, start_date"


@dataclass
class Pill:
    id: int
    user_id: int
    name: str
    dose: str
    times: str
    days_total: int
    days_left: int
    active: int
    created_at: str
    start_date: str


def get_conn():
    return sqlite3.connect(DB_PATH, timeout=30)


def init_db():
    db_dir = os.path.dirname(DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = get_conn()
    try:
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                timezone_offset INTEGER DEFAULT 3
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS pills (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                name TEXT,
                dose TEXT,
                times TEXT,
                days_total INTEGER,
                days_left INTEGER,
                active INTEGER DEFAULT 1,
                created_at TEXT
            )
        """)
        c.execute("""
            CREATE TABLE IF NOT EXISTS taken_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                pill_id INTEGER,
                taken_at TEXT
            )
        """)

        # Миграции для баз, созданных старыми версиями бота
        pill_cols = {row[1] for row in c.execute("PRAGMA table_info(pills)").fetchall()}
        if "start_date" not in pill_cols:
            c.execute("ALTER TABLE pills ADD COLUMN start_date TEXT")
        rows = c.execute(
            "SELECT id, created_at FROM pills WHERE start_date IS NULL OR start_date = ''"
        ).fetchall()
        for pid, created_at in rows:
            sd = (created_at or "")[:10]
            try:
                date.fromisoformat(sd)
            except ValueError:
                sd = date.today().isoformat()
            c.execute("UPDATE pills SET start_date=? WHERE id=?", (sd, pid))

        log_cols = {row[1] for row in c.execute("PRAGMA table_info(taken_log)").fetchall()}
        if "taken_date" not in log_cols:
            c.execute("ALTER TABLE taken_log ADD COLUMN taken_date TEXT")
        rows = c.execute(
            "SELECT id, taken_at FROM taken_log WHERE taken_date IS NULL OR taken_date = ''"
        ).fetchall()
        for tid, taken_at in rows:
            td = (taken_at or "")[:10]
            try:
                date.fromisoformat(td)
            except ValueError:
                td = date.today().isoformat()
            c.execute("UPDATE taken_log SET taken_date=? WHERE id=?", (td, tid))

        conn.commit()
    finally:
        conn.close()


def _row_to_pill(row) -> Optional[Pill]:
    if row is None:
        return None
    return Pill(*row)


def user_exists(user_id: int) -> bool:
    conn = get_conn()
    try:
        row = conn.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone()
    finally:
        conn.close()
    return row is not None


def get_user_tz(user_id: int) -> int:
    conn = get_conn()
    try:
        row = conn.execute("SELECT timezone_offset FROM users WHERE user_id=?", (user_id,)).fetchone()
    finally:
        conn.close()
    return row[0] if row and row[0] is not None else DEFAULT_TZ_OFFSET


def set_user_tz(user_id: int, offset: int):
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO users (user_id, timezone_offset) VALUES (?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET timezone_offset=excluded.timezone_offset",
            (user_id, offset),
        )
        conn.commit()
    finally:
        conn.close()


def add_pill(user_id: int, name: str, dose: str, times: str, days_total: int, start_date: str) -> int:
    conn = get_conn()
    try:
        cur = conn.execute(
            """
            INSERT INTO pills (user_id, name, dose, times, days_total, days_left, active, created_at, start_date)
            VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?)
            """,
            (
                user_id,
                name,
                dose,
                times,
                days_total,
                days_total if days_total > 0 else 0,
                datetime.now(timezone.utc).isoformat(),
                start_date,
            ),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def get_pill_by_id(pill_id: int) -> Optional[Pill]:
    conn = get_conn()
    try:
        row = conn.execute(
            f"SELECT {PILL_COLUMNS} FROM pills WHERE id=?", (pill_id,)
        ).fetchone()
    finally:
        conn.close()
    return _row_to_pill(row)


def get_user_pills(user_id: int, tz_offset: Optional[int] = None, today: Optional[date] = None):
    """Активные (не истёкшие) таблетки пользователя.

    Курс истекает по календарным дням в часовом поясе пользователя, а не по
    количеству нажатий «Выпил».
    """
    if tz_offset is None:
        tz_offset = get_user_tz(user_id)
    if today is None:
        today = today_for_tz(tz_offset)

    conn = get_conn()
    try:
        c = conn.cursor()
        rows = c.execute(
            f"SELECT {PILL_COLUMNS} FROM pills WHERE user_id=? AND active=1 ORDER BY id",
            (user_id,),
        ).fetchall()
        result = []
        changed = False
        for row in rows:
            pill = _row_to_pill(row)
            if not pill_is_current(pill, today):
                c.execute("UPDATE pills SET active=0, days_left=0 WHERE id=?", (pill.id,))
                changed = True
                continue
            remaining = pill_days_left(pill, today)
            new_left = remaining if remaining is not None else 0
            if pill.days_left != new_left:
                c.execute("UPDATE pills SET days_left=? WHERE id=?", (new_left, pill.id))
                pill.days_left = new_left
                changed = True
            result.append(pill)
        if changed:
            conn.commit()
        return result
    finally:
        conn.close()


def deactivate_pill(pill_id: int):
    conn = get_conn()
    try:
        conn.execute("UPDATE pills SET active=0, days_left=0 WHERE id=?", (pill_id,))
        conn.commit()
    finally:
        conn.close()


def delete_pill(pill_id: int):
    deactivate_pill(pill_id)


def mark_taken(user_id: int, pill_id: int, tz_offset: int, now_utc: Optional[datetime] = None) -> str:
    """Логирует приём таблетки и возвращает локальную дату пользователя (YYYY-MM-DD)."""
    now_utc = now_utc or datetime.now(timezone.utc)
    local_date = (now_utc + timedelta(hours=tz_offset)).date().isoformat()
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO taken_log (user_id, pill_id, taken_at, taken_date) VALUES (?, ?, ?, ?)",
            (user_id, pill_id, now_utc.isoformat(), local_date),
        )
        conn.commit()
    finally:
        conn.close()
    return local_date


def get_taken_count(pill_id: int, taken_date: str) -> int:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM taken_log WHERE pill_id=? AND taken_date=?",
            (pill_id, taken_date),
        ).fetchone()
    finally:
        conn.close()
    return row[0] if row else 0


# ── Время и форматирование ────────────────────────────────────────────────────

def today_for_tz(tz_offset: int) -> date:
    return (datetime.now(timezone.utc) + timedelta(hours=tz_offset)).date()


def _parse_date(value: str) -> Optional[date]:
    try:
        return date.fromisoformat((value or "")[:10])
    except (TypeError, ValueError):
        return None


def pill_days_left(pill: Pill, today: date) -> Optional[int]:
    """Сколько дней курса осталось (включая сегодня). None — постоянный приём."""
    if not pill.days_total or pill.days_total <= 0:
        return None
    start = _parse_date(pill.start_date) or _parse_date(pill.created_at) or today
    elapsed = max(0, (today - start).days)
    return max(0, pill.days_total - elapsed)


def pill_is_current(pill: Pill, today: date) -> bool:
    if not pill.active:
        return False
    remaining = pill_days_left(pill, today)
    return remaining is None or remaining > 0


def parse_times(times_str: str):
    """Строго разбирает '8:00, 20:00' в список (h, m). При ошибке возвращает []."""
    result = []
    seen = set()
    for raw in (times_str or "").replace(";", ",").split(","):
        t = raw.strip()
        if not t:
            continue
        parts = t.split(":")
        if len(parts) != 2:
            return []
        try:
            h, m = int(parts[0].strip()), int(parts[1].strip())
        except ValueError:
            return []
        if not (0 <= h <= 23 and 0 <= m <= 59):
            return []
        if (h, m) in seen:
            continue
        seen.add((h, m))
        result.append((h, m))
    return result


def format_times(times) -> str:
    return ", ".join(f"{h}:{m:02d}" for h, m in times)


def local_to_utc(h: int, m: int, tz_offset: int):
    """Конвертируем локальное время в UTC."""
    total_minutes = (h * 60 + m - tz_offset * 60) % (24 * 60)
    return total_minutes // 60, total_minutes % 60


def days_label(days: int) -> str:
    if days <= 0:
        return "постоянно"
    if days % 100 in (11, 12, 13, 14):
        word = "дней"
    elif days % 10 == 1:
        word = "день"
    elif days % 10 in (2, 3, 4):
        word = "дня"
    else:
        word = "дней"
    return f"{days} {word}"


def format_pill(pill: Pill, today: date) -> str:
    name = html.escape(pill.name or "", quote=False)
    text = f"💊 <b>{name}</b>"
    if pill.dose:
        text += f" — {html.escape(pill.dose, quote=False)}"
    times = parse_times(pill.times)
    text += f"\n🕐 Время: {html.escape(format_times(times) if times else (pill.times or ''), quote=False)}"
    remaining = pill_days_left(pill, today)
    if remaining is None:
        text += "\n📅 Постоянный приём"
    else:
        text += f"\n📅 Осталось дней: {remaining} из {pill.days_total}"
    return text


def main_menu() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(MENU_ADD), KeyboardButton(MENU_LIST)],
            [KeyboardButton(MENU_TOOK), KeyboardButton(MENU_DELETE)],
            [KeyboardButton(MENU_TZ)],
        ],
        resize_keyboard=True,
    )


def timezone_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(name, callback_data=f"tz_{offset}")] for name, offset in TIMEZONES.items()]
    )


def parse_callback_id(data: Optional[str], prefix: str) -> Optional[int]:
    if not data or not data.startswith(prefix):
        return None
    try:
        return int(data[len(prefix):])
    except ValueError:
        return None


# ── Планирование напоминаний ──────────────────────────────────────────────────

def schedule_pill_reminders(job_queue, pill_id: int, user_id: int, times_str: str, tz_offset: int) -> int:
    if job_queue is None:
        return 0
    scheduled = 0
    for h, m in parse_times(times_str):
        utc_h, utc_m = local_to_utc(h, m, tz_offset)
        job_queue.run_daily(
            send_reminder,
            time=dt_time(hour=utc_h, minute=utc_m, tzinfo=timezone.utc),
            data={"user_id": user_id, "pill_id": pill_id},
            name=f"pill_{pill_id}_{h:02d}_{m:02d}",
        )
        scheduled += 1
    return scheduled


def _jobs_snapshot(job_queue):
    try:
        return list(job_queue.jobs())
    except Exception:
        return []


def remove_pill_jobs(job_queue, pill_id: int):
    if job_queue is None:
        return
    for job in _jobs_snapshot(job_queue):
        data = getattr(job, "data", None)
        if isinstance(data, dict) and data.get("pill_id") == pill_id:
            job.schedule_removal()


def restore_reminders(job_queue) -> int:
    """Восстанавливает напоминания из БД (после перезапуска/деплоя)."""
    if job_queue is None:
        return 0
    existing_pills = {
        job.data.get("pill_id")
        for job in _jobs_snapshot(job_queue)
        if isinstance(getattr(job, "data", None), dict)
    }
    conn = get_conn()
    restored = 0
    try:
        c = conn.cursor()
        tz_by_user = dict(c.execute("SELECT user_id, timezone_offset FROM users").fetchall())
        rows = c.execute(f"SELECT {PILL_COLUMNS} FROM pills WHERE active=1 ORDER BY id").fetchall()
        changed = False
        for row in rows:
            pill = _row_to_pill(row)
            tz = tz_by_user.get(pill.user_id, DEFAULT_TZ_OFFSET)
            today = today_for_tz(tz)
            if not pill_is_current(pill, today):
                c.execute("UPDATE pills SET active=0, days_left=0 WHERE id=?", (pill.id,))
                changed = True
                continue
            remaining = pill_days_left(pill, today)
            new_left = remaining if remaining is not None else 0
            if pill.days_left != new_left:
                c.execute("UPDATE pills SET days_left=? WHERE id=?", (new_left, pill.id))
                changed = True
            if pill.id in existing_pills:
                continue
            schedule_pill_reminders(job_queue, pill.id, pill.user_id, pill.times, tz)
            restored += 1
        if changed:
            conn.commit()
    finally:
        conn.close()
    return restored


def reschedule_user_reminders(job_queue, user_id: int):
    """Пересоздаёт напоминания пользователя (например, после смены часового пояса)."""
    if job_queue is None:
        return
    for job in _jobs_snapshot(job_queue):
        data = getattr(job, "data", None)
        if isinstance(data, dict) and data.get("user_id") == user_id:
            job.schedule_removal()

    tz = get_user_tz(user_id)
    today = today_for_tz(tz)
    conn = get_conn()
    try:
        c = conn.cursor()
        rows = c.execute(
            f"SELECT {PILL_COLUMNS} FROM pills WHERE user_id=? AND active=1 ORDER BY id",
            (user_id,),
        ).fetchall()
        changed = False
        for row in rows:
            pill = _row_to_pill(row)
            if not pill_is_current(pill, today):
                c.execute("UPDATE pills SET active=0, days_left=0 WHERE id=?", (pill.id,))
                changed = True
                continue
            remaining = pill_days_left(pill, today)
            new_left = remaining if remaining is not None else 0
            if pill.days_left != new_left:
                c.execute("UPDATE pills SET days_left=? WHERE id=?", (new_left, pill.id))
                changed = True
            schedule_pill_reminders(job_queue, pill.id, pill.user_id, pill.times, tz)
        if changed:
            conn.commit()
    finally:
        conn.close()


# ── Команды ───────────────────────────────────────────────────────────────────

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if user_exists(user_id):
        await update.message.reply_text(
            "Привет! 💊\n\n"
            "➕ /add — добавить таблетку\n"
            "📋 /list — мои таблетки\n"
            "✅ /took — отметить, что выпил\n"
            "🗑 /delete — удалить таблетку\n"
            "🌍 /timezone — сменить часовой пояс",
            reply_markup=main_menu(),
        )
    else:
        await ask_timezone(update, context)


async def ask_timezone(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Привет! 💊 Я помогу не забывать пить таблетки.\n\n"
        "Сначала выбери свой часовой пояс 👇",
        reply_markup=timezone_keyboard(),
    )


async def timezone_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "Выбери свой часовой пояс 👇",
        reply_markup=timezone_keyboard(),
    )


async def timezone_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    try:
        offset = int(query.data.split("_", 1)[1])
    except (IndexError, ValueError):
        await query.edit_message_text("Не удалось определить часовой пояс 🤔")
        return
    if offset not in TIMEZONES.values():
        await query.edit_message_text("Неизвестный часовой пояс 🤔")
        return

    set_user_tz(user_id, offset)
    reschedule_user_reminders(context.job_queue, user_id)

    tz_name = next((k for k, v in TIMEZONES.items() if v == offset), f"UTC+{offset}")
    await query.edit_message_text(
        f"✅ Часовой пояс сохранён: {tz_name}\n\n"
        "Теперь добавь первую таблетку через /add 💊"
    )
    try:
        await context.bot.send_message(
            chat_id=query.message.chat_id,
            text="Меню под рукой 👇",
            reply_markup=main_menu(),
        )
    except Exception as e:  # меню не критично — не роняем обработчик
        logger.warning("Не удалось отправить меню: %s", e)


async def list_pills(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    tz = get_user_tz(user_id)
    today = today_for_tz(tz)
    pills = get_user_pills(user_id, tz_offset=tz, today=today)
    if not pills:
        await update.message.reply_text(
            "Нет активных таблеток. Добавь через /add 💊", reply_markup=main_menu()
        )
        return
    text = "Твои таблетки:\n\n" + "\n\n".join(format_pill(p, today) for p in pills)
    await update.message.reply_text(text, parse_mode=HTML, reply_markup=main_menu())


async def took_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    pills = get_user_pills(user_id)
    if not pills:
        await update.message.reply_text(
            "Нет активных таблеток. Добавь через /add 💊", reply_markup=main_menu()
        )
        return
    keyboard = []
    for pill in pills:
        label = f"✅ {pill.name}" + (f" ({pill.dose})" if pill.dose else "")
        keyboard.append([InlineKeyboardButton(label, callback_data=f"took_{pill.id}")])
    await update.message.reply_text("Что выпил? 👇", reply_markup=InlineKeyboardMarkup(keyboard))


async def took_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    pill_id = parse_callback_id(query.data, "took_")
    if pill_id is None:
        await query.edit_message_text("Некорректная кнопка 🤔")
        return

    pill = get_pill_by_id(pill_id)
    if not pill or pill.user_id != user_id:
        await query.edit_message_text("Таблетка не найдена 🤔")
        return

    tz = get_user_tz(user_id)
    today = today_for_tz(tz)
    if not pill.active or not pill_is_current(pill, today):
        await query.edit_message_text("Курс по этой таблетке уже завершён ✅")
        return

    mark_taken(user_id, pill_id, tz)
    name = html.escape(pill.name or "", quote=False)
    remaining = pill_days_left(pill, today)
    if remaining is not None:
        times = parse_times(pill.times)
        taken_today = get_taken_count(pill_id, today.isoformat())
        if remaining <= 1 and times and taken_today >= len(times):
            text = f"✅ <b>{name}</b> — отмечено!\n\n🎉 Курс завершён, молодец!"
        else:
            text = (
                f"✅ <b>{name}</b> — отмечено! Так держать 💪\n"
                f"📅 Осталось дней: {remaining} из {pill.days_total}"
            )
    else:
        text = f"✅ <b>{name}</b> — отмечено! Так держать 💪"
    # Убираем клавиатуру, чтобы нельзя было отметить один приём дважды
    await query.edit_message_text(text, parse_mode=HTML, reply_markup=None)


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    pills = get_user_pills(user_id)
    if not pills:
        await update.message.reply_text("Нет активных таблеток.", reply_markup=main_menu())
        return
    keyboard = [
        [InlineKeyboardButton(f"🗑 {pill.name}", callback_data=f"del_{pill.id}")]
        for pill in pills
    ]
    await update.message.reply_text("Какую удалить?", reply_markup=InlineKeyboardMarkup(keyboard))


async def delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    user_id = update.effective_user.id
    pill_id = parse_callback_id(query.data, "del_")
    if pill_id is None:
        await query.edit_message_text("Некорректная кнопка 🤔")
        return
    pill = get_pill_by_id(pill_id)
    if not pill or pill.user_id != user_id:
        await query.edit_message_text("Не найдено.")
        return
    delete_pill(pill_id)
    remove_pill_jobs(context.job_queue, pill_id)
    name = html.escape(pill.name or "", quote=False)
    await query.edit_message_text(f"🗑 <b>{name}</b> удалена.", parse_mode=HTML)


# ── Добавление таблетки ───────────────────────────────────────────────────────

def menu_guard(handler):
    """Если во время диалога нажата кнопка меню — корректно выходим из диалога."""

    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        text = (update.message.text or "").strip()
        if text in MENU_BUTTONS:
            if text == MENU_ADD:
                return await add_start(update, context)
            await handle_menu(update, context)
            return ConversationHandler.END
        return await handler(update, context)

    wrapper.__name__ = handler.__name__
    return wrapper


async def add_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if not user_exists(user_id):
        await ask_timezone(update, context)
        return ConversationHandler.END
    context.user_data.clear()
    await update.message.reply_text(
        "Как называется таблетка или лекарство?\n\n"
        "Например: <b>Аугментин</b>, <b>Витамин Д</b>, <b>Сироп от кашля</b>\n\n"
        "Для отмены — /cancel",
        parse_mode=HTML,
    )
    return ENTER_NAME


@menu_guard
async def enter_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    name = (update.message.text or "").strip()
    if not name:
        await update.message.reply_text("Напиши название таблетки текстом 🙂")
        return ENTER_NAME
    context.user_data["name"] = name
    await update.message.reply_text(
        "Какая доза?\n\n"
        "Например: <b>1 таблетка</b>, <b>5 мл</b>, <b>2 капсулы</b>\n"
        "Или напиши <b>—</b>, если доза не важна",
        parse_mode=HTML,
    )
    return ENTER_DOSE


@menu_guard
async def enter_dose(update: Update, context: ContextTypes.DEFAULT_TYPE):
    dose = (update.message.text or "").strip()
    context.user_data["dose"] = "" if dose in ("—", "-", "–") else dose
    await update.message.reply_text(
        "В какое время принимать? (по твоему местному времени)\n\n"
        "Напиши через запятую:\n"
        "<b>8:00</b> — один раз утром\n"
        "<b>8:00, 20:00</b> — утром и вечером\n"
        "<b>8:00, 14:00, 20:00</b> — три раза в день",
        parse_mode=HTML,
    )
    return ENTER_TIMES


@menu_guard
async def enter_times(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    times = parse_times(raw)
    if not times:
        await update.message.reply_text(
            "Не понял формат 🤔 Напиши время вот так: <b>8:00</b> или <b>8:00, 20:00</b>\n"
            "Часы от 0 до 23, минуты от 0 до 59.",
            parse_mode=HTML,
        )
        return ENTER_TIMES
    context.user_data["times"] = format_times(times)
    await update.message.reply_text(
        "Сколько дней принимать?\n\n"
        "Напиши число, например <b>7</b> или <b>14</b>\n"
        "Если постоянно — напиши <b>0</b>",
        parse_mode=HTML,
    )
    return ENTER_DAYS


@menu_guard
async def enter_days(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = (update.message.text or "").strip()
    try:
        days = int(raw)
    except ValueError:
        await update.message.reply_text(
            "Напиши число, например <b>7</b> или <b>0</b>", parse_mode=HTML
        )
        return ENTER_DAYS
    if days < 0:
        await update.message.reply_text(
            "Число дней не может быть отрицательным. Напиши <b>7</b> или <b>0</b> (постоянно).",
            parse_mode=HTML,
        )
        return ENTER_DAYS

    if not all(k in context.user_data for k in ("name", "dose", "times")):
        await update.message.reply_text("Что-то пошло не так. Начни заново: /add")
        return ConversationHandler.END

    user_id = update.effective_user.id
    name = context.user_data["name"]
    dose = context.user_data["dose"]
    times_str = context.user_data["times"]
    tz_offset = get_user_tz(user_id)
    start_date = today_for_tz(tz_offset).isoformat()

    pill_id = add_pill(user_id, name, dose, times_str, days, start_date)
    schedule_pill_reminders(context.job_queue, pill_id, user_id, times_str, tz_offset)

    safe_name = html.escape(name, quote=False)
    text = f"✅ Добавлено!\n\n💊 <b>{safe_name}</b>"
    if dose:
        text += f" — {html.escape(dose, quote=False)}"
    text += (
        f"\n🕐 Время: {html.escape(times_str, quote=False)}"
        f"\n📅 Курс: {days_label(days)}\n\n"
        "Буду напоминать вовремя 🌸"
    )
    await update.message.reply_text(text, parse_mode=HTML, reply_markup=main_menu())
    context.user_data.clear()
    return ConversationHandler.END


async def cancel_add(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.clear()
    await update.message.reply_text("Отменено.", reply_markup=main_menu())
    return ConversationHandler.END


# ── Напоминания ───────────────────────────────────────────────────────────────

async def send_reminder(context: ContextTypes.DEFAULT_TYPE):
    job = context.job
    data = job.data if isinstance(job.data, dict) else {}
    user_id = data.get("user_id")
    pill_id = data.get("pill_id")
    if user_id is None or pill_id is None:
        job.schedule_removal()
        return

    pill = get_pill_by_id(pill_id)
    if not pill or pill.user_id != user_id or not pill.active:
        job.schedule_removal()
        return

    tz = get_user_tz(user_id)
    today = today_for_tz(tz)
    if not pill_is_current(pill, today):
        deactivate_pill(pill_id)
        job.schedule_removal()
        return

    name = html.escape(pill.name or "", quote=False)
    text = f"💊 Время выпить <b>{name}</b>!"
    if pill.dose:
        text += f"\nДоза: {html.escape(pill.dose, quote=False)}"

    keyboard = [[InlineKeyboardButton("✅ Выпил", callback_data=f"took_{pill.id}")]]
    try:
        await context.bot.send_message(
            chat_id=user_id,
            text=text,
            parse_mode=HTML,
            reply_markup=InlineKeyboardMarkup(keyboard),
        )
    except Exception as e:
        logger.error("Ошибка напоминания %s: %s", user_id, e)


async def handle_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if text == MENU_ADD:
        return await add_start(update, context)
    if text == MENU_LIST:
        return await list_pills(update, context)
    if text == MENU_TOOK:
        return await took_cmd(update, context)
    if text == MENU_DELETE:
        return await delete_cmd(update, context)
    if text == MENU_TZ:
        return await timezone_cmd(update, context)
    await update.message.reply_text(
        "Не понял 🤔 Выбери действие в меню или отправь /start.",
        reply_markup=main_menu(),
    )
    return None


# ── Запуск ────────────────────────────────────────────────────────────────────

async def post_init(application: Application):
    try:
        await application.bot.set_my_commands([
            BotCommand("start", "Запуск и меню"),
            BotCommand("add", "Добавить таблетку"),
            BotCommand("list", "Мои таблетки"),
            BotCommand("took", "Отметить, что выпил"),
            BotCommand("delete", "Удалить таблетку"),
            BotCommand("timezone", "Сменить часовой пояс"),
            BotCommand("cancel", "Отменить добавление"),
        ])
    except Exception as e:
        logger.warning("Не удалось установить список команд: %s", e)
    restored = restore_reminders(application.job_queue)
    logger.info("Восстановлено таблеток с напоминаниями: %s", restored)


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.error("Ошибка при обработке обновления: %s", context.error, exc_info=context.error)


def register_handlers(app: Application):
    add_handler = ConversationHandler(
        entry_points=[
            CommandHandler("add", add_start),
            MessageHandler(filters.Regex("^" + re.escape(MENU_ADD) + "$"), add_start),
        ],
        states={
            ENTER_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_name)],
            ENTER_DOSE: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_dose)],
            ENTER_TIMES: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_times)],
            ENTER_DAYS: [MessageHandler(filters.TEXT & ~filters.COMMAND, enter_days)],
        },
        fallbacks=[CommandHandler("cancel", cancel_add)],
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("list", list_pills))
    app.add_handler(CommandHandler("took", took_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("timezone", timezone_cmd))
    app.add_handler(add_handler)
    app.add_handler(CallbackQueryHandler(timezone_callback, pattern=r"^tz_"))
    app.add_handler(CallbackQueryHandler(took_callback, pattern=r"^took_"))
    app.add_handler(CallbackQueryHandler(delete_callback, pattern=r"^del_"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_menu))


def build_application() -> Application:
    builder = ApplicationBuilder().token(TELEGRAM_TOKEN).post_init(post_init)
    if TELEGRAM_API_BASE_URL:
        builder = builder.base_url(TELEGRAM_API_BASE_URL)
    app = builder.build()
    register_handlers(app)
    app.add_error_handler(error_handler)
    return app


def main():
    if not TELEGRAM_TOKEN:
        raise SystemExit(
            "Не задан токен бота: укажи TELEGRAM_TOKEN (или BOT_TOKEN / TELEGRAM_BOT_TOKEN) в переменных окружения или файле .env"
        )
    logging.basicConfig(
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        level=logging.INFO,
    )
    init_db()
    app = build_application()
    keep_alive()
    logger.info("Бот запущен")
    app.run_polling()


if __name__ == "__main__":
    main()

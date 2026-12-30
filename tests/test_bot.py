import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# Чтобы импорт bot.py не создал/не тронул рабочую pills.db
_IMPORT_TMP = tempfile.TemporaryDirectory()
os.environ["PILLS_DB_PATH"] = os.path.join(_IMPORT_TMP.name, "import_placeholder.db")

import bot  # noqa: E402


# ── Фейки Telegram-объектов ───────────────────────────────────────────────────

class FakeUser:
    def __init__(self, user_id):
        self.id = user_id


class FakeMessage:
    def __init__(self, text=None, chat_id=100, message_id=1):
        self.text = text
        self.chat_id = chat_id
        self.message_id = message_id
        self.replies = []

    async def reply_text(self, text, **kwargs):
        self.replies.append((text, kwargs))
        return self


class FakeQuery:
    def __init__(self, data, message=None, chat_id=100):
        self.data = data
        self.message = message or FakeMessage(chat_id=chat_id)
        self.edits = []
        self.answered = 0

    async def answer(self):
        self.answered += 1

    async def edit_message_text(self, text, **kwargs):
        self.edits.append((text, kwargs))
        return self


class FakeUpdate:
    def __init__(self, user_id=1, text=None, callback_query=None, chat_id=None):
        self.effective_user = FakeUser(user_id)
        self.effective_chat = SimpleNamespace(id=chat_id if chat_id is not None else user_id)
        self.message = FakeMessage(text=text, chat_id=self.effective_chat.id)
        self.callback_query = callback_query


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kwargs):
        self.sent.append({"chat_id": chat_id, "text": text, **kwargs})
        return FakeMessage(text=text, chat_id=chat_id)


class FakeJob:
    def __init__(self, time=None, data=None, name=None, callback=None):
        self.time = time
        self.data = data
        self.name = name
        self.callback = callback
        self.removed = False

    def schedule_removal(self):
        self.removed = True


class FakeJobQueue:
    def __init__(self):
        self._jobs = []

    def run_daily(self, callback, time, data=None, name=None, **kwargs):
        job = FakeJob(time=time, data=data, name=name, callback=callback)
        self._jobs.append(job)
        return job

    def run_repeating(self, *args, **kwargs):  # pragma: no cover
        raise AssertionError("run_repeating не должен вызываться")

    def jobs(self):
        return tuple(j for j in self._jobs if not j.removed)


class FakeContext:
    def __init__(self, job_queue=None, bot=None):
        self.user_data = {}
        self.job_queue = job_queue if job_queue is not None else FakeJobQueue()
        self.bot = bot or FakeBot()
        self.error = None


# ── Чистые функции ────────────────────────────────────────────────────────────

class TimeParsingTests(unittest.TestCase):
    def test_parse_times_valid(self):
        self.assertEqual(bot.parse_times("8:00, 20:00"), [(8, 0), (20, 0)])
        self.assertEqual(bot.parse_times(" 08:05 ; 20:30 "), [(8, 5), (20, 30)])
        self.assertEqual(bot.parse_times("0:00, 23:59"), [(0, 0), (23, 59)])

    def test_parse_times_dedupes(self):
        self.assertEqual(bot.parse_times("8:00, 8:00, 20:00"), [(8, 0), (20, 0)])
        self.assertEqual(bot.parse_times("8:0, 08:00"), [(8, 0)])

    def test_parse_times_invalid(self):
        for bad in ["", "   ", "25:00", "8:60", "-1:00", "8", "abc", "8:00:00", "8:00, abc", "8:00, 24:00"]:
            with self.subTest(bad=bad):
                self.assertEqual(bot.parse_times(bad), [])

    def test_format_times(self):
        self.assertEqual(bot.format_times([(8, 0), (20, 5)]), "8:00, 20:05")

    def test_local_to_utc(self):
        self.assertEqual(bot.local_to_utc(8, 0, 3), (5, 0))
        self.assertEqual(bot.local_to_utc(1, 30, 5), (20, 30))
        self.assertEqual(bot.local_to_utc(23, 0, 12), (11, 0))
        self.assertEqual(bot.local_to_utc(0, 30, 2), (22, 30))
        self.assertEqual(bot.local_to_utc(9, 20, 7), (2, 20))

    def test_days_label(self):
        self.assertEqual(bot.days_label(0), "постоянно")
        self.assertEqual(bot.days_label(1), "1 день")
        self.assertEqual(bot.days_label(2), "2 дня")
        self.assertEqual(bot.days_label(5), "5 дней")
        self.assertEqual(bot.days_label(11), "11 дней")
        self.assertEqual(bot.days_label(21), "21 день")
        self.assertEqual(bot.days_label(112), "112 дней")


class DbPathResolutionTests(unittest.TestCase):
    def test_resolve_db_path_priority(self):
        with mock.patch.dict(os.environ, {"PILLS_DB_PATH": "/x/custom.db", "DATA_DIR": "/app/data"}):
            self.assertEqual(bot.resolve_db_path(), "/x/custom.db")
        env = {k: v for k, v in os.environ.items() if k != "PILLS_DB_PATH"}
        env["DATA_DIR"] = "/app/data"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(bot.resolve_db_path(), os.path.join("/app/data", "pills.db"))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot.resolve_db_path(), os.path.join(bot.BASE_DIR, "pills.db"))


# ── База данных и логика курса ────────────────────────────────────────────────

class DbTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_db_path = bot.DB_PATH
        bot.DB_PATH = os.path.join(self.tmp.name, "pills.db")
        bot.init_db()
        self.today = bot.today_for_tz(3)

    def tearDown(self):
        bot.DB_PATH = self._old_db_path
        self.tmp.cleanup()


class DbLogicTests(DbTestCase):
    def test_timezone_defaults_and_update(self):
        self.assertEqual(bot.get_user_tz(1), 3)
        self.assertFalse(bot.user_exists(1))
        bot.set_user_tz(1, 7)
        self.assertTrue(bot.user_exists(1))
        self.assertEqual(bot.get_user_tz(1), 7)
        bot.set_user_tz(1, 2)
        self.assertEqual(bot.get_user_tz(1), 2)

    def test_mark_taken_does_not_decrement_days_left(self):
        bot.set_user_tz(10, 3)
        start = self.today.isoformat()
        pid = bot.add_pill(10, "Витамин Д", "1 капля", "8:00, 20:00", 7, start)
        now = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        for _ in range(4):  # 4 приёма за один день
            bot.mark_taken(10, pid, 3, now_utc=now)
        pills = bot.get_user_pills(10, tz_offset=3, today=date.fromisoformat(start))
        self.assertEqual(len(pills), 1)
        self.assertEqual(pills[0].days_left, 7)
        self.assertEqual(bot.get_taken_count(pid, "2026-01-01"), 4)

    def test_course_expires_by_calendar_days(self):
        bot.set_user_tz(10, 3)
        pid = bot.add_pill(10, "Антибиотик", "", "8:00", 7, "2026-01-01")
        d = lambda s: date.fromisoformat(s)
        pill = bot.get_pill_by_id(pid)
        self.assertEqual(bot.pill_days_left(pill, d("2026-01-01")), 7)
        self.assertEqual(bot.pill_days_left(pill, d("2026-01-03")), 5)
        self.assertEqual(bot.pill_days_left(pill, d("2026-01-07")), 1)
        self.assertTrue(bot.pill_is_current(pill, d("2026-01-07")))
        self.assertEqual(bot.pill_days_left(pill, d("2026-01-08")), 0)
        self.assertFalse(bot.pill_is_current(pill, d("2026-01-08")))
        # В список на 7-й день ещё попадает
        self.assertEqual(len(bot.get_user_pills(10, tz_offset=3, today=d("2026-01-07"))), 1)
        # На 8-й день — уже нет, и запись деактивируется
        self.assertEqual(bot.get_user_pills(10, tz_offset=3, today=d("2026-01-08")), [])
        pill = bot.get_pill_by_id(pid)
        self.assertEqual(pill.active, 0)
        self.assertEqual(pill.days_left, 0)

    def test_permanent_pill_never_expires(self):
        pid = bot.add_pill(10, "Постоянная", "", "8:00", 0, "2020-01-01")
        pill = bot.get_pill_by_id(pid)
        self.assertIsNone(bot.pill_days_left(pill, date(2035, 1, 1)))
        self.assertTrue(bot.pill_is_current(pill, date(2035, 1, 1)))
        pills = bot.get_user_pills(10, tz_offset=3, today=date(2035, 1, 1))
        self.assertEqual([p.id for p in pills], [pid])

    def test_mark_taken_local_date_respects_timezone(self):
        now = datetime(2026, 1, 1, 22, 30, tzinfo=timezone.utc)
        self.assertEqual(bot.mark_taken(1, 1, 1, now_utc=now), "2026-01-01")  # 23:30
        self.assertEqual(bot.mark_taken(1, 1, 2, now_utc=now), "2026-01-02")  # 00:30
        self.assertEqual(bot.mark_taken(1, 1, 3, now_utc=now), "2026-01-02")  # 01:30

    def test_format_pill_escapes_html_and_shows_remaining(self):
        pill = bot.Pill(1, 10, "Витамин_D <3>", "1 & 2", "8:00, 20:00", 7, 7, 1, "", "2026-01-01")
        text = bot.format_pill(pill, date(2026, 1, 3))
        self.assertIn("Витамин_D &lt;3&gt;", text)
        self.assertIn("1 &amp; 2", text)
        self.assertIn("Осталось дней: 5 из 7", text)
        self.assertIn("8:00, 20:00", text)

    def test_init_db_migrates_old_schema_without_data_loss(self):
        old_path = os.path.join(self.tmp.name, "old.db")
        conn = sqlite3.connect(old_path)
        conn.execute("CREATE TABLE users (user_id INTEGER PRIMARY KEY, timezone_offset INTEGER DEFAULT 3)")
        conn.execute("""CREATE TABLE pills (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, name TEXT, dose TEXT, times TEXT,
            days_total INTEGER, days_left INTEGER, active INTEGER DEFAULT 1, created_at TEXT)""")
        conn.execute("CREATE TABLE taken_log (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER, pill_id INTEGER, taken_at TEXT)")
        conn.execute("INSERT INTO users VALUES (4242, 7)")
        conn.execute("INSERT INTO pills (user_id, name, dose, times, days_total, days_left, active, created_at) VALUES (4242, 'Витамин Д', 'капля', '9:20', 0, 0, 1, '2026-05-17T12:44:30.309561')")
        conn.execute("INSERT INTO taken_log (user_id, pill_id, taken_at) VALUES (4242, 1, '2026-05-17T12:45:09.241262')")
        conn.commit()
        conn.close()

        bot.DB_PATH = old_path
        bot.init_db()

        pill = bot.get_pill_by_id(1)
        self.assertEqual(pill.name, "Витамин Д")
        self.assertEqual(pill.user_id, 4242)
        self.assertEqual(pill.start_date, "2026-05-17")
        self.assertEqual(pill.active, 1)
        conn = bot.get_conn()
        row = conn.execute("SELECT taken_date FROM taken_log WHERE id=1").fetchone()
        conn.close()
        self.assertEqual(row[0], "2026-05-17")
        # Повторный вызов init_db безопасен
        bot.init_db()


# ── Диалог добавления ─────────────────────────────────────────────────────────

class AddFlowTests(unittest.IsolatedAsyncioTestCase, DbTestCase):
    async def test_add_requires_timezone_for_new_user(self):
        ctx = FakeContext()
        update = FakeUpdate(user_id=500, text="")
        state = await bot.add_start(update, ctx)
        self.assertEqual(state, bot.ConversationHandler.END)
        text, kwargs = update.message.replies[-1]
        self.assertIn("часовой пояс", text)
        self.assertIn("reply_markup", kwargs)

    async def test_full_add_flow(self):
        uid = 100
        bot.set_user_tz(uid, 3)
        ctx = FakeContext()
        q = ctx.job_queue

        update = FakeUpdate(user_id=uid)
        self.assertEqual(await bot.add_start(update, ctx), bot.ENTER_NAME)

        update.message.text = "Витамин_D <3 мг>"
        self.assertEqual(await bot.enter_name(update, ctx), bot.ENTER_DOSE)
        self.assertEqual(ctx.user_data["name"], "Витамин_D <3 мг>")

        update.message.text = "—"
        self.assertEqual(await bot.enter_dose(update, ctx), bot.ENTER_TIMES)
        self.assertEqual(ctx.user_data["dose"], "")

        update.message.text = "8:00, 20:00"
        self.assertEqual(await bot.enter_times(update, ctx), bot.ENTER_DAYS)
        self.assertEqual(ctx.user_data["times"], "8:00, 20:00")

        update.message.text = "7"
        self.assertEqual(await bot.enter_days(update, ctx), bot.ConversationHandler.END)

        pills = bot.get_user_pills(uid, tz_offset=3, today=bot.today_for_tz(3))
        self.assertEqual(len(pills), 1)
        pill = pills[0]
        self.assertEqual(pill.name, "Витамин_D <3 мг>")
        self.assertEqual(pill.dose, "")
        self.assertEqual(pill.times, "8:00, 20:00")
        self.assertEqual(pill.days_total, 7)
        self.assertEqual(pill.start_date, bot.today_for_tz(3).isoformat())

        jobs = q.jobs()
        self.assertEqual(len(jobs), 2)
        utc_times = sorted((j.time.hour, j.time.minute) for j in jobs)
        self.assertEqual(utc_times, [(5, 0), (17, 0)])  # UTC+3
        for job in jobs:
            self.assertEqual(job.time.tzinfo, timezone.utc)
            self.assertEqual(job.data, {"user_id": uid, "pill_id": pill.id})
        self.assertEqual({j.name for j in jobs}, {f"pill_{pill.id}_08_00", f"pill_{pill.id}_20_00"})

        text, kwargs = update.message.replies[-1]
        self.assertEqual(kwargs.get("parse_mode"), "HTML")
        self.assertIn("Витамин_D &lt;3 мг&gt;", text)
        self.assertIn("7 дней", text)
        self.assertIn("8:00, 20:00", text)
        self.assertIn("reply_markup", kwargs)

    async def test_invalid_times_and_days_reprompt(self):
        uid = 101
        bot.set_user_tz(uid, 3)
        ctx = FakeContext()
        update = FakeUpdate(user_id=uid)
        await bot.add_start(update, ctx)
        update.message.text = "Тест"
        await bot.enter_name(update, ctx)
        update.message.text = "1 шт"
        await bot.enter_dose(update, ctx)

        for bad in ["25:00", "8:60", "abc", "8", ""]:
            update.message.text = bad
            self.assertEqual(await bot.enter_times(update, ctx), bot.ENTER_TIMES)
            self.assertIn("Не понял формат", update.message.replies[-1][0])
        self.assertEqual(bot.get_user_pills(uid), [])

        update.message.text = "8:00, 08:00, 20:30"
        self.assertEqual(await bot.enter_times(update, ctx), bot.ENTER_DAYS)
        self.assertEqual(ctx.user_data["times"], "8:00, 20:30")

        for bad in ["abc", "-1", "1.5", ""]:
            update.message.text = bad
            self.assertEqual(await bot.enter_days(update, ctx), bot.ENTER_DAYS)
        self.assertEqual(bot.get_user_pills(uid), [])

        update.message.text = "0"
        self.assertEqual(await bot.enter_days(update, ctx), bot.ConversationHandler.END)
        pills = bot.get_user_pills(uid)
        self.assertEqual(len(pills), 1)
        self.assertEqual(pills[0].days_total, 0)
        self.assertIn("постоянно", update.message.replies[-1][0])
        self.assertEqual(len(ctx.job_queue.jobs()), 2)

    async def test_menu_button_during_add_ends_dialog(self):
        uid = 102
        bot.set_user_tz(uid, 3)
        ctx = FakeContext()
        update = FakeUpdate(user_id=uid)
        await bot.add_start(update, ctx)
        update.message.text = bot.MENU_LIST
        state = await bot.enter_name(update, ctx)
        self.assertEqual(state, bot.ConversationHandler.END)
        self.assertIn("Нет активных таблеток", update.message.replies[-1][0])
        self.assertNotIn("name", ctx.user_data)

    async def test_menu_add_restarts_dialog(self):
        uid = 103
        bot.set_user_tz(uid, 3)
        ctx = FakeContext()
        update = FakeUpdate(user_id=uid)
        await bot.add_start(update, ctx)
        update.message.text = "Первая"
        await bot.enter_name(update, ctx)
        update.message.text = bot.MENU_ADD
        state = await bot.enter_dose(update, ctx)
        self.assertEqual(state, bot.ENTER_NAME)
        self.assertNotIn("name", ctx.user_data)
        self.assertIn("Как называется", update.message.replies[-1][0])

    async def test_enter_days_without_state_restarts(self):
        uid = 104
        bot.set_user_tz(uid, 3)
        ctx = FakeContext()
        update = FakeUpdate(user_id=uid, text="7")
        self.assertEqual(await bot.enter_days(update, ctx), bot.ConversationHandler.END)
        self.assertIn("/add", update.message.replies[-1][0])
        self.assertEqual(bot.get_user_pills(uid), [])


# ── Напоминания и кнопки ──────────────────────────────────────────────────────

class ReminderTests(unittest.IsolatedAsyncioTestCase, DbTestCase):
    def _make_pill(self, uid=1, tz=3, days=7, times="9:20", start=None, name="Витамин Д", dose="1 капля"):
        bot.set_user_tz(uid, tz)
        if start is None:
            start = bot.today_for_tz(tz) - timedelta(days=days - 1)
        return bot.add_pill(uid, name, dose, times, days, start.isoformat())

    async def test_restore_reminders_on_startup(self):
        pid1 = self._make_pill(uid=1, tz=7, days=14, times="9:20, 21:00")
        pid2 = self._make_pill(uid=2, tz=2, days=0, times="8:00", start=date(2020, 1, 1), name="Постоянная")
        expired = self._make_pill(uid=1, tz=7, days=3, times="10:00", start=date(2020, 1, 1), name="Старая")
        deleted = self._make_pill(uid=1, tz=7, days=7, times="11:00", name="Удалённая")
        bot.delete_pill(deleted)

        q = FakeJobQueue()
        self.assertEqual(bot.restore_reminders(q), 2)  # pid1 (2 времени) + pid2 (1)

        jobs = q.jobs()
        self.assertEqual(len(jobs), 3)
        by_pill = {}
        for job in jobs:
            by_pill.setdefault(job.data["pill_id"], []).append(job)
        self.assertEqual(sorted((j.time.hour, j.time.minute) for j in by_pill[pid1]), [(2, 20), (14, 0)])
        self.assertEqual([(j.time.hour, j.time.minute) for j in by_pill[pid2]], [(6, 0)])
        self.assertNotIn(expired, by_pill)
        self.assertNotIn(deleted, by_pill)
        self.assertEqual(bot.get_pill_by_id(expired).active, 0)
        for job in jobs:
            self.assertEqual(job.time.tzinfo, timezone.utc)

        # Повторный вызов не плодит дубли
        self.assertEqual(bot.restore_reminders(q), 0)
        self.assertEqual(len(q.jobs()), 3)

    async def test_send_reminder(self):
        pid = self._make_pill(uid=1, tz=3, days=7, times="9:20", name="Витамин_D <3>", dose="1 & 2")
        ctx = FakeContext()
        ctx.job = FakeJob(data={"user_id": 1, "pill_id": pid})
        await bot.send_reminder(ctx)

        self.assertEqual(len(ctx.bot.sent), 1)
        msg = ctx.bot.sent[0]
        self.assertEqual(msg["chat_id"], 1)
        self.assertEqual(msg["parse_mode"], "HTML")
        self.assertIn("Витамин_D &lt;3&gt;", msg["text"])
        self.assertIn("1 &amp; 2", msg["text"])
        markup = msg["reply_markup"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data, f"took_{pid}")
        self.assertFalse(ctx.job.removed)

    async def test_send_reminder_stops_for_deleted_or_expired_pill(self):
        pid = self._make_pill(uid=1, tz=3, days=7)
        bot.delete_pill(pid)
        ctx = FakeContext()
        ctx.job = FakeJob(data={"user_id": 1, "pill_id": pid})
        await bot.send_reminder(ctx)
        self.assertEqual(ctx.bot.sent, [])
        self.assertTrue(ctx.job.removed)

        # Истёкший курс (active=1, но дата вышла)
        expired = self._make_pill(uid=1, tz=3, days=3, start=date(2020, 1, 1), name="Старая")
        ctx2 = FakeContext()
        ctx2.job = FakeJob(data={"user_id": 1, "pill_id": expired})
        await bot.send_reminder(ctx2)
        self.assertEqual(ctx2.bot.sent, [])
        self.assertTrue(ctx2.job.removed)
        self.assertEqual(bot.get_pill_by_id(expired).active, 0)

    async def test_send_reminder_ignores_foreign_pill_id(self):
        pid = self._make_pill(uid=1, tz=3, days=7)
        ctx = FakeContext()
        ctx.job = FakeJob(data={"user_id": 999, "pill_id": pid})
        await bot.send_reminder(ctx)
        self.assertEqual(ctx.bot.sent, [])
        self.assertTrue(ctx.job.removed)

    async def test_took_callback_marks_taken_and_removes_keyboard(self):
        uid = 1
        pid = self._make_pill(uid=uid, tz=3, days=7, name="Витамин_D <3>")
        query = FakeQuery(f"took_{pid}", chat_id=uid)
        update = FakeUpdate(user_id=uid, callback_query=query)
        ctx = FakeContext()
        await bot.took_callback(update, ctx)

        self.assertEqual(query.answered, 1)
        self.assertEqual(len(query.edits), 1)
        text, kwargs = query.edits[0]
        self.assertEqual(kwargs["parse_mode"], "HTML")
        self.assertIn("Витамин_D &lt;3&gt;", text)
        self.assertIsNone(kwargs["reply_markup"])
        self.assertEqual(bot.get_taken_count(pid, bot.today_for_tz(3).isoformat()), 1)

    async def test_took_callback_foreign_user_cannot_mark(self):
        pid = self._make_pill(uid=1, tz=3, days=7)
        query = FakeQuery(f"took_{pid}", chat_id=999)
        update = FakeUpdate(user_id=999, callback_query=query)
        await bot.took_callback(update, FakeContext())
        self.assertEqual(bot.get_taken_count(pid, bot.today_for_tz(3).isoformat()), 0)
        self.assertIn("не найдена", query.edits[0][0])

    async def test_took_callback_invalid_data(self):
        query = FakeQuery("took_abc")
        update = FakeUpdate(user_id=1, callback_query=query)
        await bot.took_callback(update, FakeContext())
        self.assertIn("Некорректная кнопка", query.edits[0][0])

    async def test_repeat_took_callbacks_do_not_shorten_course(self):
        uid = 1
        pid = self._make_pill(uid=uid, tz=3, days=7, times="8:00, 20:00", start=bot.today_for_tz(3))
        for _ in range(4):
            query = FakeQuery(f"took_{pid}", chat_id=uid)
            await bot.took_callback(FakeUpdate(user_id=uid, callback_query=query), FakeContext())
        pill = bot.get_pill_by_id(pid)
        self.assertEqual(pill.active, 1)
        self.assertEqual(bot.pill_days_left(pill, bot.today_for_tz(3)), 7)
        self.assertEqual(bot.get_taken_count(pid, bot.today_for_tz(3).isoformat()), 4)

    async def test_last_day_completion_message(self):
        uid = 1
        bot.set_user_tz(uid, 3)
        today = bot.today_for_tz(3)
        pid = bot.add_pill(uid, "Последний день", "", "8:00", 7, (today - timedelta(days=6)).isoformat())
        query = FakeQuery(f"took_{pid}", chat_id=uid)
        await bot.took_callback(FakeUpdate(user_id=uid, callback_query=query), FakeContext())
        self.assertIn("Курс завершён", query.edits[0][0])

    async def test_delete_callback_ownership_and_job_cleanup(self):
        uid = 1
        pid = self._make_pill(uid=uid, tz=3, days=7, times="8:00")
        other_pid = self._make_pill(uid=2, tz=3, days=7, times="9:00", name="Чужая")
        q = FakeJobQueue()
        bot.restore_reminders(q)
        jobs_before = q.jobs()
        self.assertEqual(len(jobs_before), 2)

        # Чужой пользователь не может удалить таблетку
        query = FakeQuery(f"del_{pid}", chat_id=999)
        await bot.delete_callback(FakeUpdate(user_id=999, callback_query=query), FakeContext(job_queue=q))
        self.assertIn("Не найдено", query.edits[0][0])
        self.assertEqual(bot.get_pill_by_id(pid).active, 1)
        self.assertEqual(len(q.jobs()), 2)

        # Владелец удаляет — снимается только его job
        query = FakeQuery(f"del_{pid}", chat_id=uid)
        await bot.delete_callback(FakeUpdate(user_id=uid, callback_query=query), FakeContext(job_queue=q))
        self.assertIn("удалена", query.edits[0][0])
        self.assertIn("Витамин Д", query.edits[0][0])
        self.assertEqual(bot.get_pill_by_id(pid).active, 0)
        remaining = q.jobs()
        self.assertEqual(len(remaining), 1)
        self.assertEqual(remaining[0].data["pill_id"], other_pid)

    async def test_timezone_change_reschedules_jobs(self):
        uid = 1
        pid = self._make_pill(uid=uid, tz=3, days=7, times="8:00")
        q = FakeJobQueue()
        bot.restore_reminders(q)
        old_jobs = q.jobs()
        self.assertEqual([(j.time.hour, j.time.minute) for j in old_jobs], [(5, 0)])

        query = FakeQuery("tz_6", chat_id=uid)
        update = FakeUpdate(user_id=uid, callback_query=query)
        ctx = FakeContext(job_queue=q)
        await bot.timezone_callback(update, ctx)

        self.assertEqual(bot.get_user_tz(uid), 6)
        self.assertTrue(all(j.removed for j in old_jobs))
        active_jobs = q.jobs()
        self.assertEqual(len(active_jobs), 1)
        self.assertEqual((active_jobs[0].time.hour, active_jobs[0].time.minute), (2, 0))
        self.assertEqual(active_jobs[0].data, {"user_id": uid, "pill_id": pid})
        self.assertIn("UTC+6", query.edits[0][0])
        # После выбора пояса бот отправляет сообщение с меню
        self.assertEqual(len(ctx.bot.sent), 1)
        self.assertEqual(ctx.bot.sent[0]["chat_id"], uid)

    async def test_timezone_change_expires_old_course(self):
        # Курс был начат "вчера" по UTC+3; при переходе на UTC+12 может наступить следующий день
        uid = 1
        bot.set_user_tz(uid, 3)
        # Берём дату, которая при сдвиге +9 часов точно станет следующей
        today = bot.today_for_tz(3)
        pid = bot.add_pill(uid, "Однодневный", "", "8:00", 1, (today - timedelta(days=1)).isoformat())
        q = FakeJobQueue()
        bot.restore_reminders(q)  # уже истёк по UTC+3 -> не запланирован
        self.assertEqual(q.jobs(), ())
        self.assertEqual(bot.get_pill_by_id(pid).active, 0)

    async def test_invalid_timezone_callback(self):
        query = FakeQuery("tz_99", chat_id=1)
        await bot.timezone_callback(FakeUpdate(user_id=1, callback_query=query), FakeContext())
        self.assertIn("Неизвестный часовой пояс", query.edits[0][0])

    async def test_handle_menu_unknown_text(self):
        update = FakeUpdate(user_id=1, text="привет")
        await bot.handle_menu(update, FakeContext())
        self.assertIn("Не понял", update.message.replies[-1][0])


class ApplicationBuildTests(unittest.TestCase):
    def test_build_application_has_updater_and_handlers(self):
        old_token = bot.TELEGRAM_TOKEN
        old_base = bot.TELEGRAM_API_BASE_URL
        bot.TELEGRAM_TOKEN = "123456:TEST_TOKEN"
        bot.TELEGRAM_API_BASE_URL = ""
        try:
            app = bot.build_application()
        finally:
            bot.TELEGRAM_TOKEN = old_token
            bot.TELEGRAM_API_BASE_URL = old_base
        # Регрессия: раньше было .updater(None), из-за чего run_polling падал с RuntimeError
        self.assertIsNotNone(app.updater)
        self.assertIsNotNone(app.job_queue)
        handlers = app.handlers[0]
        self.assertTrue(any(isinstance(h, bot.ConversationHandler) for h in handlers))
        self.assertTrue(any(isinstance(h, bot.CallbackQueryHandler) for h in handlers))


if __name__ == "__main__":
    unittest.main()

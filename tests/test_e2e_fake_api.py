"""E2E-смоук: запускаем настоящий bot.py против локального фейкового Telegram Bot API.

Проверяет, что бот реально стартует (run_polling + post_init + keep-alive),
отвечает на /start, проходит диалог добавления таблетки, показывает список,
отмечает приём и удаляет таблетку.
"""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BOT_DIR = Path(__file__).resolve().parent.parent
TOKEN = "123456:FAKE_TOKEN"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


class FakeTelegram:
    def __init__(self):
        self.lock = threading.Lock()
        self.updates = []
        self.update_id = 1
        self.msg_id = 1000
        self.sent = []       # sendMessage
        self.edits = []      # editMessageText
        self.answered = []   # answerCallbackQuery
        self.commands = None
        self.api_calls = []
        self.get_updates_calls = 0
        self.server = None
        self.port = None

    # ── управление из теста ──
    def _next_msg_id(self):
        self.msg_id += 1
        return self.msg_id

    def queue_message(self, user_id, text, chat_id=None):
        with self.lock:
            mid = self._next_msg_id()
            message = {
                "message_id": mid,
                "date": int(time.time()),
                "chat": {"id": chat_id or user_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Tester"},
                "text": text,
            }
            if text.startswith("/"):
                cmd = text.split()[0]
                message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(cmd)}]
            self.updates.append({"update_id": self.update_id, "message": message})
            self.update_id += 1
        return mid

    def queue_callback(self, user_id, data, message_id=None, chat_id=None):
        with self.lock:
            mid = message_id or self._next_msg_id()
            self.updates.append({
                "update_id": self.update_id,
                "callback_query": {
                    "id": str(uuid.uuid4()),
                    "from": {"id": user_id, "is_bot": False, "first_name": "Tester"},
                    "chat_instance": "test-instance",
                    "data": data,
                    "message": {
                        "message_id": mid,
                        "date": int(time.time()),
                        "chat": {"id": chat_id or user_id, "type": "private"},
                        "text": "bot message",
                    },
                },
            })
            self.update_id += 1
        return mid

    def start(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length else b""
                ctype = (self.headers.get("Content-Type") or "").lower()
                if "application/json" in ctype:
                    params = json.loads(raw.decode("utf-8") or "{}")
                else:
                    parsed = urllib.parse.parse_qs(raw.decode("utf-8"), keep_blank_values=True)
                    params = {k: v[-1] for k, v in parsed.items()}
                path = self.path.split("?", 1)[0]
                method = path.rsplit("/", 1)[-1]
                result = fake.handle(method, params)
                body = json.dumps({"ok": True, "result": result}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()

    # ── эмуляция методов Bot API ──
    def _message(self, chat_id, text, message_id=None):
        return {
            "message_id": message_id or self._next_msg_id(),
            "date": int(time.time()),
            "chat": {"id": chat_id, "type": "private"},
            "text": text,
        }

    def handle(self, method, params):
        with self.lock:
            self.api_calls.append(method)
        if method == "getMe":
            return {"id": 999, "is_bot": True, "first_name": "TestBot", "username": "test_bot"}
        if method == "setMyCommands":
            with self.lock:
                self.commands = params.get("commands")
            return True
        if method == "getUpdates":
            offset = int(params.get("offset", 0) or 0)
            with self.lock:
                self.get_updates_calls += 1
                pending = [u for u in self.updates if u["update_id"] >= offset]
                self.updates = [u for u in self.updates if u["update_id"] >= offset]
            if pending:
                return pending
            time.sleep(0.1)
            return []
        if method == "sendMessage":
            chat_id = int(params["chat_id"])
            text = params["text"]
            reply_markup = params.get("reply_markup")
            if isinstance(reply_markup, str):
                try:
                    reply_markup = json.loads(reply_markup)
                except ValueError:
                    pass
            with self.lock:
                self.sent.append({
                    "chat_id": chat_id,
                    "text": text,
                    "parse_mode": params.get("parse_mode"),
                    "reply_markup": reply_markup,
                })
            return self._message(chat_id, text)
        if method == "editMessageText":
            chat_id = int(params.get("chat_id", 0) or 0)
            text = params["text"]
            reply_markup = params.get("reply_markup")
            if isinstance(reply_markup, str):
                try:
                    reply_markup = json.loads(reply_markup)
                except ValueError:
                    pass
            with self.lock:
                self.edits.append({
                    "chat_id": chat_id,
                    "message_id": int(params.get("message_id", 0) or 0),
                    "text": text,
                    "parse_mode": params.get("parse_mode"),
                    "reply_markup": reply_markup,
                })
            return self._message(chat_id, text, int(params.get("message_id", 0) or 0))
        if method == "answerCallbackQuery":
            with self.lock:
                self.answered.append(params.get("callback_query_id"))
            return True
        if method == "deleteWebhook":
            return True
        # Неизвестный метод — не роняем сервер, возвращаем True
        return True


def wait_for(predicate, timeout=10.0, interval=0.05, message="timeout"):
    deadline = time.time() + timeout
    last_exc = None
    while time.time() < deadline:
        try:
            value = predicate()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
        time.sleep(interval)
    raise AssertionError(f"{message} (last_exc={last_exc!r})")


class BotE2ETests(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "pills.db")
        self.log_path = os.path.join(self.tmp.name, "bot.log")
        self.fake = FakeTelegram()
        self.fake.start()
        self.alive_port = free_port()
        env = os.environ.copy()
        env.update({
            "TELEGRAM_TOKEN": TOKEN,
            "TELEGRAM_API_BASE_URL": f"http://127.0.0.1:{self.fake.port}/bot",
            "PILLS_DB_PATH": self.db_path,
            "PORT": str(self.alive_port),
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
        })
        self.log_file = open(self.log_path, "w", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, str(BOT_DIR / "bot.py")],
            cwd=str(BOT_DIR),
            env=env,
            stdout=self.log_file,
            stderr=subprocess.STDOUT,
        )

    def tearDown(self):
        if getattr(self, "proc", None) and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)
        try:
            self.log_file.close()
        except Exception:
            pass
        self.fake.stop()
        self.tmp.cleanup()

    def bot_log(self):
        try:
            with open(self.log_path, encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def wait_sent(self, count, timeout=10.0):
        def check():
            if self.proc.poll() is not None:
                raise AssertionError(f"bot process exited with code {self.proc.returncode}\n{self.bot_log()}")
            return len(self.fake.sent) >= count and list(self.fake.sent)
        return wait_for(check, timeout=timeout, message=f"no {count} sendMessage calls\n{self.bot_log()}")

    def wait_edits(self, count, timeout=10.0):
        def check():
            if self.proc.poll() is not None:
                raise AssertionError(f"bot process exited with code {self.proc.returncode}\n{self.bot_log()}")
            return len(self.fake.edits) >= count and list(self.fake.edits)
        return wait_for(check, timeout=timeout, message=f"no {count} editMessageText calls\n{self.bot_log()}")

    def db_one(self, sql, args=()):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(sql, args).fetchone()
        finally:
            conn.close()

    def test_bot_starts_and_full_user_flow(self):
        uid = 777

        # 1. Бот стартует, регистрирует команды, слушает keep-alive порт
        wait_for(lambda: "setMyCommands" in self.fake.api_calls, message="bot did not call setMyCommands\n" + self.bot_log())
        with urllib.request.urlopen(f"http://127.0.0.1:{self.alive_port}/", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            self.assertIn(b"alive", resp.read())
        self.assertIsNotNone(self.fake.commands)

        # 2. /start для нового пользователя -> выбор часового пояса
        self.fake.queue_message(uid, "/start")
        sent = self.wait_sent(1)
        self.assertIn("часовой пояс", sent[0]["text"])
        tz_markup = sent[0]["reply_markup"]
        callbacks = [b["callback_data"] for row in tz_markup["inline_keyboard"] for b in row]
        self.assertIn("tz_3", callbacks)
        self.assertEqual(len(callbacks), 11)

        # 3. Выбор пояса UTC+3 -> сохранение + меню
        self.fake.queue_callback(uid, "tz_3")
        edits = self.wait_edits(1)
        self.assertIn("UTC+3", edits[0]["text"])
        sent = self.wait_sent(2)
        self.assertIn("keyboard", sent[1]["reply_markup"])
        self.assertEqual(self.db_one("SELECT timezone_offset FROM users WHERE user_id=?", (uid,)), (3,))

        # 4. Добавление таблетки через кнопку меню (не команду)
        self.fake.queue_message(uid, "➕ Добавить таблетку")
        sent = self.wait_sent(3)
        self.assertIn("Как называется", sent[2]["text"])

        self.fake.queue_message(uid, "Витамин_D <3 мг>")
        sent = self.wait_sent(4)
        self.assertIn("Какая доза", sent[3]["text"])

        self.fake.queue_message(uid, "—")
        sent = self.wait_sent(5)
        self.assertIn("В какое время", sent[4]["text"])

        # Невалидное время -> переспрашивает, таблетка не создаётся
        self.fake.queue_message(uid, "25:99")
        sent = self.wait_sent(6)
        self.assertIn("Не понял формат", sent[5]["text"])
        self.assertIsNotNone(self.db_one("SELECT name FROM sqlite_master WHERE type='table' AND name='pills'"))
        self.assertEqual(self.db_one("SELECT COUNT(*) FROM pills"), (0,))

        self.fake.queue_message(uid, "8:00, 20:00")
        sent = self.wait_sent(7)
        self.assertIn("Сколько дней", sent[6]["text"])

        self.fake.queue_message(uid, "7")
        sent = self.wait_sent(8)
        confirm = sent[7]
        self.assertEqual(confirm["parse_mode"], "HTML")
        self.assertIn("Витамин_D &lt;3 мг&gt;", confirm["text"])
        self.assertIn("7 дней", confirm["text"])
        self.assertIn("8:00, 20:00", confirm["text"])
        pill_row = self.db_one("SELECT id, user_id, name, dose, times, days_total, active, start_date FROM pills")
        self.assertEqual(pill_row[1:], (uid, "Витамин_D <3 мг>", "", "8:00, 20:00", 7, 1, pill_row[7]))
        pill_id = pill_row[0]

        # 5. Список таблеток
        self.fake.queue_message(uid, "📋 Мои таблетки")
        sent = self.wait_sent(9)
        self.assertIn("Твои таблетки", sent[8]["text"])
        self.assertIn("Витамин_D &lt;3 мг&gt;", sent[8]["text"])
        self.assertIn("Осталось дней: 7 из 7", sent[8]["text"])

        # 6. Отметка приёма
        self.fake.queue_message(uid, "✅ Выпил")
        sent = self.wait_sent(10)
        took_buttons = sent[9]["reply_markup"]["inline_keyboard"]
        self.assertEqual(took_buttons[0][0]["callback_data"], f"took_{pill_id}")

        self.fake.queue_callback(uid, f"took_{pill_id}")
        edits = self.wait_edits(2)
        took_edit = edits[1]
        self.assertIn("Витамин_D &lt;3 мг&gt;", took_edit["text"])
        self.assertIn("отмечено", took_edit["text"])
        self.assertIsNone(took_edit["reply_markup"])
        self.assertEqual(self.db_one("SELECT COUNT(*) FROM taken_log WHERE pill_id=?", (pill_id,)), (1,))
        # Курс не должен укорачиваться от одного нажатия
        self.assertEqual(self.db_one("SELECT active FROM pills WHERE id=?", (pill_id,)), (1,))

        # 7. Удаление
        self.fake.queue_message(uid, "/delete")
        sent = self.wait_sent(11)
        del_buttons = sent[10]["reply_markup"]["inline_keyboard"]
        self.assertEqual(del_buttons[0][0]["callback_data"], f"del_{pill_id}")
        self.fake.queue_callback(uid, f"del_{pill_id}")
        edits = self.wait_edits(3)
        self.assertIn("удалена", edits[2]["text"])
        self.assertEqual(self.db_one("SELECT active FROM pills WHERE id=?", (pill_id,)), (0,))

        # 8. Чужой пользователь не может отметить/удалить таблетку по callback_data
        #    (создаём активную таблетку напрямую в БД и пробуем чужой callback)
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            "INSERT INTO pills (user_id, name, dose, times, days_total, days_left, active, created_at, start_date) "
            "VALUES (?, 'Чужая', '', '9:00', 0, 0, 1, datetime('now'), date('now'))",
            (uid,),
        )
        conn.commit()
        foreign_pid = conn.execute("SELECT MAX(id) FROM pills").fetchone()[0]
        conn.close()
        self.fake.queue_callback(888, f"took_{foreign_pid}")
        edits = self.wait_edits(4)
        self.assertIn("не найдена", edits[3]["text"])
        self.assertEqual(self.db_one("SELECT COUNT(*) FROM taken_log WHERE pill_id=?", (foreign_pid,)), (0,))
        self.fake.queue_callback(888, f"del_{foreign_pid}")
        edits = self.wait_edits(5)
        self.assertIn("Не найдено", edits[4]["text"])
        self.assertEqual(self.db_one("SELECT active FROM pills WHERE id=?", (foreign_pid,)), (1,))

        # 9. В логе нет трейсбеков
        time.sleep(0.3)
        log = self.bot_log()
        self.assertNotIn("Traceback", log)
        self.assertNotIn("Ошибка при обработке обновления", log)
        self.assertIsNone(self.proc.poll(), log)


if __name__ == "__main__":
    unittest.main()

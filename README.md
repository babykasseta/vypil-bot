# 💊 Выпил? — Telegram-бот напоминаний о таблетках

Бот @vypil_bot: помогает не забывать принимать лекарства, напоминает в нужное время по часовому поясу пользователя и ведёт отметки о приёме.

## Возможности

- `/start` — меню и выбор часового пояса
- `/add` (или кнопка «➕ Добавить таблетку») — добавить лекарство: название, доза, время, срок курса
- `/list` — активные таблетки и сколько дней курса осталось
- `/took` (или напоминание с кнопкой «✅ Выпил») — отметить приём
- `/delete` — удалить таблетку
- `/timezone` — сменить часовой пояс (напоминания пересчитываются)

## Запуск локально

```bash
pip install -r requirements.txt
cp .env.example .env   # вписать TELEGRAM_TOKEN
python bot.py
```

База данных — SQLite (`pills.db` рядом с `bot.py`, путь можно задать через `PILLS_DB_PATH`).

## Тесты

```bash
python -m unittest discover -s tests -v
```

- `tests/test_bot.py` — 35 модульных тестов: разбор времени, логика курса, миграция старой БД, диалог добавления, напоминания, права доступа к кнопкам.
- `tests/test_e2e_fake_api.py` — сквозной тест: запускает настоящий `bot.py` против локального фейкового Telegram Bot API и проходит весь сценарий пользователя.

## Деплой

### Bothost — бесплатно (тариф Starter, 0 ₽/мес)

Бесплатный тариф: 1 бот 24/7, 0.25 vCPU, 256 МБ RAM, 0.5 ГБ SSD, без банковской карты.
Деплой на бесплатном тарифе — из Git-репозитория (GitHub/GitLab), кнопка «Обновить из Git» в панели.

1. Зарегистрироваться на [bothost.ru](https://bothost.ru/register.php) (нужна только почта, карта не нужна).
2. Код уже лежит в публичном репозитории: <https://github.com/babykasseta/vypil-bot> (`.env` и `*.db` в него не попадают — они в `.gitignore`).
3. Создать бота: [bothost.ru/create-bot.php](https://bothost.ru/create-bot.php)
   - Название: любое, например `vypil-bot`
   - Платформа: **Telegram**, библиотека: `python-telegram-bot` (или просто Python)
   - Bot Token: токен от @BotFather — Bothost сам передаст его в контейнер как `BOT_TOKEN`, бот его подхватывает
   - Git URL: `https://github.com/babykasseta/vypil-bot.git`, ветка `main`
   - В «Дополнительных настройках» главный файл: `bot.py` (если спросит)
   - Свой Dockerfile включать не нужно
4. Нажать «Создать бота» и дождаться сборки; в логах должно появиться «Бот запущен».

База данных на Bothost автоматически пишется в `/app/data/pills.db` (переменная `DATA_DIR` от платформы), поэтому переживает пересборки и обновления кода. Отдельный `Dockerfile` на Bothost включать не нужно — достаточно автоопределения Python по `requirements.txt` и `bothost.json`.

### Docker (VPS / любой сервер с Docker)

```bash
# на сервере, в папке с проектом
cp .env.example .env   # вписать TELEGRAM_TOKEN
docker compose up -d --build
docker compose logs -f bot
```

База хранится в именованном volume `bot_data` (`/data/pills.db`), поэтому переживает перезапуски и обновления контейнера.
Чтобы перенести текущую локальную базу: `docker cp pills.db <container>:/data/pills.db` (или смонтировать файл вручную).

Без compose:

```bash
docker build -t vypil-bot .
docker run -d --name vypil-bot --restart unless-stopped \
  --env-file .env -e PILLS_DB_PATH=/data/pills.db \
  -v vypil_data:/data vypil-bot
```

### Fly.io (Docker + постоянный volume)

```bash
fly launch --no-deploy --name <уникальное-имя> --region fra
fly volumes create bot_data --size 1 --region fra
fly secrets set TELEGRAM_TOKEN=<токен>
```

В `fly.toml` добавить:

```toml
[env]
  PILLS_DB_PATH = "/data/pills.db"
  PORT = "8080"

[http_service]
  internal_port = 8080
  force_https = false
  auto_stop_machines = "off"
  auto_start_machines = true
  min_machines_running = 1

[[mounts]]
  source = "bot_data"
  destination = "/data"
```

Затем `fly deploy`. `auto_stop_machines = "off"` важен: иначе машина будет засыпать и напоминания не будут приходить вовремя.

### Render / Railway / другие PaaS

- Нужен **always-on** процесс (background worker), а не бесплатный web-сервис с засыпанием: иначе напоминания не отправляются, пока сервис спит.
- Нужен **постоянный диск** (persistent disk) для `/data/pills.db`, иначе база потеряется при редеплое.
- Start command: `python bot.py`, health check порт: `PORT` (по умолчанию 8080, `/` отвечает `Bot is alive!`).

### Важно про часовые пояса и перезапуски

- Напоминания восстанавливаются из БД при каждом старте (`restore_reminders`), поэтому перезапуск/редеплой не теряет их.
- При смене часового пояса напоминания пользователя пересоздаются под новый пояс.
- Курс считается по календарным дням в часовом поясе пользователя, а не по числу нажатий «Выпил».

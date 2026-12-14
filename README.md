# PRINT YOUR ANIMAL — Discord Update Log Bot

Discord-бот, который собирает готовые задачи из Notion (API `2025-09-03`, data sources), показывает автору эфемерный предпросмотр апдейт-лога, публикует его в Discord-канал (с crosspost для Announcement-каналов) и после успешной отправки проставляет метку релиза в Notion.

## Требования

- Python 3.11+
- `discord.py` 2.x, `httpx`, `python-dotenv`, `tzdata`
- Linux VPS с `systemd` (для продакшена)

## Настройка окружения

1. Скопируйте шаблон переменных окружения:
   ```bash
   cp .env.example .env
   ```
2. Заполните `.env` своими значениями (файл `.env` добавлен в `.gitignore`):
   - `DISCORD_TOKEN` — токен Discord-бота
   - `GUILD_ID` — ID Discord-сервера (на нём сразу регистрируется команда `/update`)
   - `UPDATE_CHANNEL_ID` — ID канала для публикации апдейт-логов
   - `ALLOWED_ROLE_ID` — ID роли, участники которой могут вызывать `/update`
   - `NOTION_TOKEN` — токен Internal Integration из Notion
   - `NOTION_DATA_SOURCE_ID` — ID data source базы задач в Notion (не Database ID)
   - `TIMEZONE` — IANA-таймзона (по умолчанию `Europe/Warsaw`)

### Права в Discord
- Пригласите бота с scopes `bot` и `applications.commands`.
- В целевом канале (`UPDATE_CHANNEL_ID`) боту нужны права:
  - `View Channel`
  - `Send Messages`
  - `Embed Links`
  - `Manage Messages` (для crosspost / публикации в Announcement-канале, если канал типа Announcement)
- Привилегированные Gateway Intents (Presence / Server Members / Message Content) **не требуются**.

### Права в Notion
- Создайте Internal Integration в Notion и предоставьте ей доступ к нужной базе данных (**Connections → Connect to**).
- Интеграции нужны права на чтение и обновление контента (`Read content`, `Update content`).
- Схема data source должна содержать свойства с точными названиями:
  - `Задача` (`title`)
  - `ID` (`unique_id`)
  - `Статус` (`status`, значение `Готово`)
  - `Тип` (`select`: `Фича` / `Баланс` / `Баг` / прочее)
  - `Для игроков` (`rich_text`)
  - `Релиз` (`rich_text`)

## Локальный запуск

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python -m bot.main
```

## Деплой на Linux VPS (systemd)

```bash
sudo useradd --system --home-dir /opt/pya-update-bot --shell /usr/sbin/nologin pyabot
sudo mkdir -p /opt/pya-update-bot
sudo cp -r . /opt/pya-update-bot
cd /opt/pya-update-bot

sudo python3 -m venv .venv
sudo .venv/bin/pip install --upgrade pip
sudo .venv/bin/pip install -r requirements.txt

# Создайте и заполните /opt/pya-update-bot/.env
sudo cp .env.example .env
sudo nano .env
sudo chmod 600 .env
sudo chown -R pyabot:pyabot /opt/pya-update-bot

# Установите и запустите systemd-сервис
sudo cp systemd/pya-update-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pya-update-bot.service
```

Просмотр логов через `journalctl`:
```bash
sudo journalctl -u pya-update-bot.service -f
```

## Использование

В Discord на сервере `GUILD_ID`:
- `/update` — соберёт задачи и предложит предпросмотр с заголовком `Update DD.MM` (по `TIMEZONE`).
- `/update title:Update 1.4 — New Filaments` — то же самое с пользовательским заголовком.

В предпросмотре доступны кнопки **«Опубликовать»** и **«Отмена»** (тайм-аут 10 минут). Поле «Релиз» в Notion заполняется меткой `<title> · <YYYY-MM-DD HH:MM>` только после успешной отправки сообщения в Discord.

## Тесты

```bash
pip install pytest
pytest
```

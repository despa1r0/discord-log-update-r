# PRINT YOUR ANIMAL — Discord Update Log & Auto-News Bot

Discord-бот, который работает с базой задач в Notion (API `2025-09-03`, data sources):
- **Автоматически публикует новости** в `NEWS_CHANNEL_ID`, как только в Notion появляются задачи с подходящим статусом, заполненным полем «Для игроков» и пустым полем «Релиз» — с заданным приветствием над embed (работают `@everyone` / пинги ролей) и сохранённым фото-баннером внутри embed.
- Поддерживает ручную публикацию с предпросмотром через `/update` (в `UPDATE_CHANNEL_ID`).
- После успешной отправки в Discord проставляет метку релиза в Notion (`<title> · <YYYY-MM-DD HH:MM>`), чтобы задачи не дублировались.

## Команды в Discord
Все команды доступны только участникам с ролью `ALLOWED_ROLE_ID`, все служебные ответы и предпросмотры — эфемерные:
- `/news_config [greeting] [image] [clear_image] [enabled]` — настроить фиксированное приветствие над embed (поддерживает `@everyone`, `<@&ROLE_ID>` и `\n` для переноса строк; `-` очищает), прикрепить фото-баннер (сохраняется локально в `data/`, ссылка никогда не протухнет) и включить/поставить на паузу автопубликацию. Вызов без параметров показывает текущие настройки и предпросмотр.
- `/statuses [statuses]` — выбрать в интерактивном меню (подгружается напрямую из Notion) или задать через запятую статусы, по которым бот забирает задачи (по умолчанию: **`На проверке`** и **`Готово`**).
- `/update [title]` — ручной сбор и публикация апдейт-лога с предпросмотром и кнопками «Опубликовать» / «Отмена».

## Настройка `.env`

Скопируйте [.env.example](.env.example) в `.env`:
- `DISCORD_TOKEN` — токен Discord-бота
- `GUILD_ID` — ID Discord-сервера (можно указать **несколько через запятую**, команды появятся на всех серверах)
- `UPDATE_CHANNEL_ID` — ID канала для ручной команды `/update` (можно указать несколько через запятую — бот выберет канал текущего сервера)
- `NEWS_CHANNEL_ID` — ID канала для автоматических новостей (можно указать **несколько через запятую** — бот разошлёт новость сразу во все указанные каналы; если оставить пустым — автопубликация выключена)
- `NEWS_POLL_INTERVAL_SECONDS` — интервал опроса Notion в секундах (необязательно, по умолчанию `60`, минимум `15`)
- `ALLOWED_ROLE_ID` — ID роли с правами управления ботом (можно указать **несколько через запятую** для разных серверов)
- `NOTION_TOKEN` — токен Internal Integration из Notion
- `NOTION_DATA_SOURCE_ID` — ID data source базы задач в Notion (не Database ID)
- `TIMEZONE` — IANA-таймзона (по умолчанию `Europe/Warsaw`)

> Настройки из `/news_config` (приветствие, фото-баннер, включение автопостинга) и `/statuses` хранятся глобально в `data/settings.json` и применяются сразу для **всех** указанных серверов.

### Права в Discord
- Scopes при приглашении: `bot` и `applications.commands`.
- Права в каналах (`UPDATE_CHANNEL_ID` и `NEWS_CHANNEL_ID`): `View Channel`, `Send Messages`, `Embed Links`, `Attach Files`, `Manage Messages` (для crosspost в Announcement-канале). Если в приветствии используется `@everyone` или пинг роли — также `Mention @everyone, @here, and All Roles`.
- Привилегированные Gateway Intents **не требуются**.

### Права в Notion
- Internal Integration (`Read content`, `Update content`), подключённая к базе через **••• → Connections**.
- Точные названия колонок: `Задача` (`title`), `ID` (`unique_id`), `Статус` (`status`), `Тип` (`select`), `Для игроков` (`rich_text`), `Релиз` (`rich_text`).

## Деплой на Linux VPS через Docker (рекомендуется)

```bash
cd /opt/pya-update-bot
cp .env.example .env
nano .env
chmod 600 .env

docker compose up -d --build
```

Полезные команды:
```bash
docker compose logs -f            # логи в реальном времени
docker compose up -d --build      # пересборка и обновление
docker compose down               # остановка
```

Все настройки (`/statuses`, приветствие и сохранённое фото из `/news_config`) хранятся в именованном Docker-томе `bot_data` (`/app/data`) и переживают перезапуски и пересборку контейнера.

## Альтернатива: запуск через systemd без Docker

```bash
sudo useradd --system --home-dir /opt/pya-update-bot --shell /usr/sbin/nologin pyabot
sudo mkdir -p /opt/pya-update-bot/data
sudo cp -r . /opt/pya-update-bot
cd /opt/pya-update-bot

sudo python3 -m venv .venv
sudo .venv/bin/pip install --upgrade pip
sudo .venv/bin/pip install -r requirements.txt

sudo cp .env.example .env
sudo nano .env
sudo chmod 600 .env
sudo chown -R pyabot:pyabot /opt/pya-update-bot

sudo cp systemd/pya-update-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pya-update-bot.service
sudo journalctl -u pya-update-bot.service -f
```

## Тесты

```bash
pip install -r requirements.txt pytest
pytest
```

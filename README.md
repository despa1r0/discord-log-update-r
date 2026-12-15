# PRINT YOUR ANIMAL — Discord Update Log & Auto-News Bot

Discord-бот, который работает с **Google Sheets** (по умолчанию) или **Notion** (переключается через `DATA_SOURCE` в `.env`):
- **Автоматически публикует новости** в `NEWS_CHANNEL_ID`, как только в таблице появляются строки с подходящим статусом, заполненным полем «Для игроков» и пустым полем «Релиз» — с заданным приветствием над embed (работают `@everyone` / пинги ролей) и сохранённым фото-баннером внутри embed.
- Поддерживает ручную публикацию с предпросмотром через `/update` (в `UPDATE_CHANNEL_ID`).
- После успешной отправки в Discord сам записывает метку релиза (`<title> · <YYYY-MM-DD HH:MM>`) в колонку «Релиз», чтобы задачи не дублировались.

## Команды в Discord
Все команды доступны только участникам с ролью `ALLOWED_ROLE_ID`, все служебные ответы и предпросмотры — эфемерные:
- `/news_config [greeting] [image] [clear_image] [enabled]` — настроить фиксированное приветствие над embed (`@everyone`, `<@&ROLE_ID>`, `\n`; `-` очищает), прикрепить фото-баннер (сохраняется в `data/`) и включить/приостановить автопостинг. Вызов без параметров показывает текущие настройки и предпросмотр.
- `/statuses [statuses]` — выбрать в интерактивном меню (подгружается из Google Sheets / Notion) или задать через запятую статусы, по которым бот забирает задачи (по умолчанию: **`На проверке`** и **`Готово`**).
- `/update [title]` — ручной сбор и публикация апдейт-лога с предпросмотром и кнопками «Опубликовать» / «Отмена».
- `/patch_note [target]` — написать патч-лог вручную, без таблицы. Открывается форма: заголовок и разделы **New**, **Balance**, **Bug Fixes**, **Other** (каждая строка — отдельный пункт, пустые разделы пропускаются). Дальше — предпросмотр с кнопками «Опубликовать» / «Отмена». `target`: канал апдейтов (по умолчанию) или канал новостей (с приветствием и фото-баннером из `/news_config`). Таблица при этом не изменяется.

## Настройка Google Sheets (Service Account)

1. Откройте [Google Cloud Console](https://console.cloud.google.com/), создайте или выберите проект.
2. Включите **Google Sheets API** (*APIs & Services → Library → Google Sheets API → Enable*).
3. Создайте сервисный аккаунт (*IAM & Admin → Service Accounts → Create Service Account*), затем во вкладке **Keys → Add Key → Create new key → JSON** скачайте JSON-файл ключа.
4. Скопируйте `client_email` из скачанного JSON (выглядит как `...@....iam.gserviceaccount.com`) и откройте доступ к вашей Google-таблице (**Поделиться / Share**) на этот email с правами **Редактор (Editor)**.
5. Скопируйте ID таблицы из её URL:
   `https://docs.google.com/spreadsheets/d/<GOOGLE_SPREADSHEET_ID>/edit`
6. В первой строке листа с задачами должны быть заголовки: `Задача`, `ID`, `Статус`, `Тип`, `Для игроков`, `Релиз` (обязательны `Статус`, `Для игроков`, `Релиз`; если `ID` пустой — подставится `ROW-<номер>`). Порядок колонок не важен, лишние колонки (`Область`, `Приоритет`, `Исполнитель` и т.д.) игнорируются.
7. Если `GOOGLE_SHEET_NAME` не задан, бот сам найдёт лист, в первой строке которого есть обязательные колонки (например, «Задачи», даже если первым идёт лист «Сводка»).
8. Тип задачи определяет раздел в посте: `Фича` → 🆕 New, `Баланс` → ⚖️ Balance, `Баг` → 🐛 Bug Fixes, всё остальное (`Правила Roblox`, `Вопрос`, …) → ✨ Other.
9. Перед записью «Релиз» бот заново находит строки по `ID`, поэтому сортировка листа во время предпросмотра не сломает отметки.

## Настройка `.env`

Скопируйте [.env.example](.env.example) в `.env`:
- `DATA_SOURCE` — `sheets` (по умолчанию) или `notion`
- `DISCORD_TOKEN` — токен Discord-бота
- `GUILD_ID` — ID Discord-сервера (можно несколько через запятую)
- `UPDATE_CHANNEL_ID` — ID канала для `/update` (можно несколько через запятую)
- `NEWS_CHANNEL_ID` — ID канала для автоновостей (необязательно; можно несколько через запятую)
- `NEWS_POLL_INTERVAL_SECONDS` — интервал опроса в секундах (по умолчанию `60`, минимум `15`)
- `ALLOWED_ROLE_ID` — ID роли с правами управления ботом (можно несколько через запятую)
- `GOOGLE_SPREADSHEET_ID` — ID Google-таблицы
- `GOOGLE_SHEET_NAME` — имя листа с задачами (необязательно; если пусто — бот найдёт лист с нужными колонками сам)
- `GOOGLE_SERVICE_ACCOUNT_FILE` — путь к JSON-ключу (в Docker: `/app/credentials/google-service-account.json`)
- `GOOGLE_SERVICE_ACCOUNT_JSON` — альтернатива файлу: JSON целиком или в base64 прямо в `.env`
- `NOTION_TOKEN` / `NOTION_DATA_SOURCE_ID` — нужны только если выставите `DATA_SOURCE=notion`
- `TIMEZONE` — IANA-таймзона (по умолчанию `Europe/Warsaw`)

> Настройки из `/news_config` и `/statuses` хранятся глобально в `data/settings.json` и применяются сразу для всех серверов.

## Деплой на Linux VPS через Docker

```bash
cd /opt/pya-update-bot
mkdir -p credentials
# Положите скачанный JSON-ключ сервисного аккаунта сюда:
# credentials/google-service-account.json
chmod 600 credentials/google-service-account.json

cp .env.example .env
nano .env
# Укажите GOOGLE_SERVICE_ACCOUNT_FILE=/app/credentials/google-service-account.json
chmod 600 .env

docker compose up -d --build
```

Полезные команды:
```bash
docker compose logs -f            # логи в реальном времени
docker compose up -d --build      # пересборка и обновление (настройки в bot_data сохраняются)
docker compose down               # остановка
```

## Тесты

```bash
pip install -r requirements.txt pytest
pytest
```

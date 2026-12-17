from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_STATUSES: tuple[str, ...] = ("На проверке", "Готово")
DEFAULT_TIMEZONE = "Europe/Warsaw"
# Status given to rows created by player /bug reports (change per server with /setup bugs)
DEFAULT_BUG_STATUS = "Новый"
MAX_STATUS_LENGTH = 100
ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_GREETING_LENGTH = 1900
NEWS_IMAGE_STEM = "news_image"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS guild_settings (
    guild_id          INTEGER PRIMARY KEY,
    update_channel_id INTEGER,
    news_channel_id   INTEGER,
    manager_role_id   INTEGER,
    spreadsheet_id    TEXT,
    sheet_name        TEXT,
    statuses          TEXT NOT NULL,
    news_enabled      INTEGER NOT NULL DEFAULT 1,
    greeting          TEXT,
    image_filename    TEXT,
    timezone          TEXT NOT NULL,
    bug_channel_id    INTEGER,
    bug_status        TEXT,
    created_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
)
"""

_UPDATABLE_COLUMNS = frozenset(
    {
        "update_channel_id",
        "news_channel_id",
        "manager_role_id",
        "spreadsheet_id",
        "sheet_name",
        "statuses",
        "news_enabled",
        "greeting",
        "image_filename",
        "timezone",
        "bug_channel_id",
        "bug_status",
    }
)

# Columns added after the first multi-server release: (name, SQL type)
_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("bug_channel_id", "INTEGER"),
    ("bug_status", "TEXT"),
)


def normalize_statuses(statuses: Sequence[str]) -> tuple[str, ...]:
    """Trim, drop empty entries, and deduplicate status names preserving order."""
    seen: set[str] = set()
    cleaned: list[str] = []
    for raw in statuses:
        name = raw.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        cleaned.append(name)
    if not cleaned:
        raise ValueError("Список статусов не может быть пустым.")
    return tuple(cleaned)


def normalize_greeting(greeting: str | None) -> str | None:
    """Convert literal '\\n' to newlines; '-' or empty clears the greeting."""
    if greeting is None:
        return None
    normalized = greeting.replace("\\n", "\n").strip()
    if not normalized or normalized == "-":
        return None
    if len(normalized) > MAX_GREETING_LENGTH:
        raise ValueError(
            f"Приветствие слишком длинное ({len(normalized)} симв., максимум {MAX_GREETING_LENGTH})."
        )
    return normalized


def validate_timezone(name: str) -> str:
    cleaned = name.strip()
    try:
        ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(
            f"Неизвестный часовой пояс: {cleaned!r}. Пример: Europe/Warsaw, Europe/Kyiv, America/New_York."
        ) from exc
    return cleaned


def normalize_bug_status(status: str) -> str:
    cleaned = status.strip()
    if not cleaned:
        raise ValueError("Статус не может быть пустым.")
    if len(cleaned) > MAX_STATUS_LENGTH:
        raise ValueError(f"Статус слишком длинный (максимум {MAX_STATUS_LENGTH} симв.).")
    return cleaned


@dataclass(frozen=True, slots=True)
class GuildSettings:
    """All per-server (guild) configuration of the bot."""

    guild_id: int
    update_channel_id: int | None = None
    news_channel_id: int | None = None
    manager_role_id: int | None = None
    spreadsheet_id: str | None = None
    sheet_name: str | None = None
    statuses: tuple[str, ...] = DEFAULT_ALLOWED_STATUSES
    news_enabled: bool = True
    greeting: str | None = None
    image_filename: str | None = None
    timezone_name: str = DEFAULT_TIMEZONE
    # Channel where players may use /bug; None means bug reports are off
    bug_channel_id: int | None = None
    bug_status: str = DEFAULT_BUG_STATUS
    # Not persisted: absolute path of the banner if the file exists
    image_path: Path | None = field(default=None, compare=False)

    @property
    def timezone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone_name)
        except (ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(DEFAULT_TIMEZONE)

    @property
    def has_sheet(self) -> bool:
        return bool(self.spreadsheet_id)

    @property
    def news_ready(self) -> bool:
        return self.news_enabled and self.news_channel_id is not None and self.has_sheet

    @property
    def bugs_ready(self) -> bool:
        return self.bug_channel_id is not None and self.has_sheet


class GuildSettingsStore:
    """SQLite-backed store of per-guild settings; banner images live in <data_dir>/guilds/<id>/."""

    def __init__(
        self,
        db_path: Path,
        *,
        default_timezone: str = DEFAULT_TIMEZONE,
    ) -> None:
        self._db_path = db_path
        self._data_dir = db_path.parent
        self._default_timezone = default_timezone
        self._lock = threading.Lock()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(_SCHEMA)
            existing = {row["name"] for row in self._conn.execute("PRAGMA table_info(guild_settings)")}
            for column, sql_type in _ADDED_COLUMNS:
                if column not in existing:
                    self._conn.execute(f"ALTER TABLE guild_settings ADD COLUMN {column} {sql_type}")
                    logger.info("Database migrated: added column guild_settings.%s.", column)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- read ---------------------------------------------------------------------------------

    def guild_dir(self, guild_id: int) -> Path:
        return self._data_dir / "guilds" / str(int(guild_id))

    def exists(self, guild_id: int) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM guild_settings WHERE guild_id = ?", (int(guild_id),)
            ).fetchone()
        return row is not None

    def get(self, guild_id: int) -> GuildSettings:
        """Return the guild's settings, or defaults if the guild was never configured."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM guild_settings WHERE guild_id = ?", (int(guild_id),)
            ).fetchone()
        if row is None:
            return GuildSettings(guild_id=int(guild_id), timezone_name=self._default_timezone)
        return self._row_to_settings(row)

    def list_all(self) -> list[GuildSettings]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM guild_settings ORDER BY guild_id").fetchall()
        return [self._row_to_settings(row) for row in rows]

    def list_news_ready(self) -> list[GuildSettings]:
        return [settings for settings in self.list_all() if settings.news_ready]

    # --- write --------------------------------------------------------------------------------

    def update(self, guild_id: int, **changes: Any) -> GuildSettings:
        """Upsert the given fields for a guild and return the new settings."""
        unknown = set(changes) - _UPDATABLE_COLUMNS
        if unknown:
            raise KeyError(f"Unknown guild setting(s): {', '.join(sorted(unknown))}")

        values = dict(changes)
        if "statuses" in values:
            values["statuses"] = json.dumps(list(normalize_statuses(values["statuses"])), ensure_ascii=False)
        if "news_enabled" in values:
            values["news_enabled"] = 1 if values["news_enabled"] else 0
        if "timezone" in values:
            values["timezone"] = validate_timezone(values["timezone"])
        if values.get("bug_status") is not None:
            values["bug_status"] = normalize_bug_status(values["bug_status"])

        gid = int(guild_id)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO guild_settings (guild_id, statuses, timezone) VALUES (?, ?, ?)",
                (
                    gid,
                    json.dumps(list(DEFAULT_ALLOWED_STATUSES), ensure_ascii=False),
                    self._default_timezone,
                ),
            )
            if values:
                assignments = ", ".join(f"{column} = ?" for column in values)
                self._conn.execute(
                    f"UPDATE guild_settings SET {assignments}, updated_at = CURRENT_TIMESTAMP "
                    "WHERE guild_id = ?",
                    (*values.values(), gid),
                )
        return self.get(gid)

    def set_statuses(self, guild_id: int, statuses: Sequence[str]) -> tuple[str, ...]:
        return self.update(guild_id, statuses=statuses).statuses

    def set_greeting(self, guild_id: int, greeting: str | None) -> GuildSettings:
        return self.update(guild_id, greeting=normalize_greeting(greeting))

    def set_news_enabled(self, guild_id: int, enabled: bool) -> GuildSettings:
        return self.update(guild_id, news_enabled=enabled)

    def save_news_image(self, guild_id: int, image_bytes: bytes, extension: str) -> Path:
        ext = extension.lower()
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"Неподдерживаемый формат изображения ({ext}). Разрешены: PNG, JPG, WEBP, GIF."
            )
        if not image_bytes:
            raise ValueError("Файл изображения пуст.")

        target_dir = self.guild_dir(guild_id)
        target_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{NEWS_IMAGE_STEM}{ext}"
        target_path = target_dir / filename

        fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), prefix=".news-image-", suffix=ext)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(image_bytes)
            os.replace(tmp_name, target_path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        old_filename = self.get(guild_id).image_filename
        if old_filename and old_filename != filename:
            (target_dir / old_filename).unlink(missing_ok=True)

        self.update(guild_id, image_filename=filename)
        logger.info("Saved news banner for guild %d (%d bytes).", guild_id, len(image_bytes))
        return target_path

    def clear_news_image(self, guild_id: int) -> GuildSettings:
        old_filename = self.get(guild_id).image_filename
        updated = self.update(guild_id, image_filename=None)
        if old_filename:
            try:
                (self.guild_dir(guild_id) / old_filename).unlink(missing_ok=True)
            except OSError:
                pass
        return updated

    def delete(self, guild_id: int) -> None:
        """Forget everything about a guild (used when the bot is removed from it)."""
        gid = int(guild_id)
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM guild_settings WHERE guild_id = ?", (gid,))
        shutil.rmtree(self.guild_dir(gid), ignore_errors=True)
        logger.info("Deleted settings and files of guild %d.", gid)

    # --- helpers ------------------------------------------------------------------------------

    def _row_to_settings(self, row: sqlite3.Row) -> GuildSettings:
        guild_id = int(row["guild_id"])
        try:
            statuses = normalize_statuses(json.loads(row["statuses"]))
        except (ValueError, TypeError):
            statuses = DEFAULT_ALLOWED_STATUSES

        image_filename = row["image_filename"]
        image_path: Path | None = None
        if image_filename:
            candidate = self.guild_dir(guild_id) / Path(image_filename).name
            if candidate.is_file():
                image_path = candidate

        return GuildSettings(
            guild_id=guild_id,
            update_channel_id=row["update_channel_id"],
            news_channel_id=row["news_channel_id"],
            manager_role_id=row["manager_role_id"],
            spreadsheet_id=row["spreadsheet_id"],
            sheet_name=row["sheet_name"],
            statuses=statuses,
            news_enabled=bool(row["news_enabled"]),
            greeting=row["greeting"],
            image_filename=image_filename,
            timezone_name=row["timezone"] or self._default_timezone,
            bug_channel_id=row["bug_channel_id"],
            bug_status=row["bug_status"] or DEFAULT_BUG_STATUS,
            image_path=image_path,
        )


@dataclass(frozen=True, slots=True)
class LegacySettings:
    """Global settings of the single-server version (data/settings.json)."""

    statuses: tuple[str, ...] = DEFAULT_ALLOWED_STATUSES
    news_enabled: bool = True
    greeting: str | None = None
    image_path: Path | None = None


def load_legacy_settings(path: Path) -> LegacySettings | None:
    """Read the old global settings.json, or None if it does not exist or is unreadable."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning("Could not read legacy settings file %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        return None

    result = LegacySettings()
    raw_statuses = data.get("allowed_statuses")
    if isinstance(raw_statuses, list) and all(isinstance(s, str) for s in raw_statuses):
        try:
            result = replace(result, statuses=normalize_statuses(raw_statuses))
        except ValueError:
            pass

    raw_news = data.get("news")
    if isinstance(raw_news, dict):
        enabled = raw_news.get("enabled")
        greeting = raw_news.get("greeting")
        image_filename = raw_news.get("image_filename")
        image_path = None
        if isinstance(image_filename, str) and image_filename.strip():
            candidate = path.parent / Path(image_filename).name
            if candidate.is_file():
                image_path = candidate
        result = replace(
            result,
            news_enabled=enabled if isinstance(enabled, bool) else True,
            greeting=greeting if isinstance(greeting, str) and greeting.strip() else None,
            image_path=image_path,
        )
    return result

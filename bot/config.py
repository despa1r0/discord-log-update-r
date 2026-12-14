from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

DEFAULT_TIMEZONE = "Europe/Warsaw"
DEFAULT_SETTINGS_PATH = "data/settings.json"
DEFAULT_NEWS_POLL_INTERVAL_SECONDS = 60
MIN_NEWS_POLL_INTERVAL_SECONDS = 15


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class Config:
    discord_token: str
    guild_id: int
    update_channel_id: int
    allowed_role_id: int
    notion_token: str
    notion_data_source_id: str
    timezone_name: str
    timezone: ZoneInfo
    settings_path: Path = Path(DEFAULT_SETTINGS_PATH)
    news_channel_id: int | None = None
    news_poll_interval_seconds: int = DEFAULT_NEWS_POLL_INTERVAL_SECONDS


def _require_str(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _require_int(name: str) -> int:
    raw = _require_str(name)
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc
    if parsed <= 0:
        raise ConfigError(f"Environment variable {name} must be a positive integer, got: {parsed}")
    return parsed


def _optional_int(name: str, *, min_value: int = 1) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc
    if parsed < min_value:
        raise ConfigError(
            f"Environment variable {name} must be >= {min_value}, got: {parsed}"
        )
    return parsed


def load_config(dotenv_path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate configuration from environment variables (and optional .env file)."""
    load_dotenv(dotenv_path=dotenv_path)

    timezone_name = os.getenv("TIMEZONE", "").strip() or DEFAULT_TIMEZONE
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid TIMEZONE value: {timezone_name!r}") from exc

    settings_path_raw = os.getenv("SETTINGS_PATH", "").strip() or DEFAULT_SETTINGS_PATH
    news_channel_id = _optional_int("NEWS_CHANNEL_ID", min_value=1)
    news_poll_interval = _optional_int(
        "NEWS_POLL_INTERVAL_SECONDS",
        min_value=MIN_NEWS_POLL_INTERVAL_SECONDS,
    )
    if news_poll_interval is None:
        news_poll_interval = DEFAULT_NEWS_POLL_INTERVAL_SECONDS

    return Config(
        discord_token=_require_str("DISCORD_TOKEN"),
        guild_id=_require_int("GUILD_ID"),
        update_channel_id=_require_int("UPDATE_CHANNEL_ID"),
        allowed_role_id=_require_int("ALLOWED_ROLE_ID"),
        notion_token=_require_str("NOTION_TOKEN"),
        notion_data_source_id=_require_str("NOTION_DATA_SOURCE_ID"),
        timezone_name=timezone_name,
        timezone=timezone,
        settings_path=Path(settings_path_raw),
        news_channel_id=news_channel_id,
        news_poll_interval_seconds=news_poll_interval,
    )

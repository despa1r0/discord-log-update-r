from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

DEFAULT_TIMEZONE = "Europe/Warsaw"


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


def load_config(dotenv_path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate configuration from environment variables (and optional .env file)."""
    load_dotenv(dotenv_path=dotenv_path)

    timezone_name = os.getenv("TIMEZONE", "").strip() or DEFAULT_TIMEZONE
    try:
        timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Invalid TIMEZONE value: {timezone_name!r}") from exc

    return Config(
        discord_token=_require_str("DISCORD_TOKEN"),
        guild_id=_require_int("GUILD_ID"),
        update_channel_id=_require_int("UPDATE_CHANNEL_ID"),
        allowed_role_id=_require_int("ALLOWED_ROLE_ID"),
        notion_token=_require_str("NOTION_TOKEN"),
        notion_data_source_id=_require_str("NOTION_DATA_SOURCE_ID"),
        timezone_name=timezone_name,
        timezone=timezone,
    )

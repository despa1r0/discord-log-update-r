from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .settings import DEFAULT_TIMEZONE, validate_timezone

DEFAULT_DATABASE_PATH = "data/bot.db"
DEFAULT_LEGACY_SETTINGS_PATH = "data/settings.json"
DEFAULT_NEWS_POLL_INTERVAL_SECONDS = 60
MIN_NEWS_POLL_INTERVAL_SECONDS = 15


class ConfigError(ValueError):
    """Raised when required configuration is missing or invalid."""


@dataclass(frozen=True, slots=True)
class LegacyConfig:
    """Single-server settings from the old .env, imported once into the per-guild database."""

    guild_ids: tuple[int, ...]
    update_channel_ids: tuple[int, ...] = ()
    news_channel_ids: tuple[int, ...] = ()
    allowed_role_ids: tuple[int, ...] = ()
    spreadsheet_id: str | None = None
    sheet_name: str | None = None
    settings_path: Path = Path(DEFAULT_LEGACY_SETTINGS_PATH)


@dataclass(frozen=True, slots=True)
class Config:
    discord_token: str
    google_service_account_file: Path | None = None
    google_service_account_json: str | None = None
    database_path: Path = Path(DEFAULT_DATABASE_PATH)
    default_timezone: str = DEFAULT_TIMEZONE
    news_poll_interval_seconds: int = DEFAULT_NEWS_POLL_INTERVAL_SECONDS
    # When set, slash commands are synced only to these guilds (instant, for development)
    dev_guild_ids: tuple[int, ...] = ()
    legacy: LegacyConfig | None = None


def _require_str(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


def _optional_str(name: str) -> str | None:
    value = os.getenv(name, "").strip()
    return value or None


def _parse_int_list(name: str, raw: str, *, min_value: int = 1) -> tuple[int, ...]:
    seen: set[int] = set()
    result: list[int] = []
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        try:
            parsed = int(token)
        except ValueError as exc:
            raise ConfigError(
                f"Environment variable {name} must contain integer ID(s), got: {token!r}"
            ) from exc
        if parsed < min_value:
            raise ConfigError(
                f"Environment variable {name} values must be >= {min_value}, got: {parsed}"
            )
        if parsed not in seen:
            seen.add(parsed)
            result.append(parsed)
    return tuple(result)


def _optional_int_list(name: str) -> tuple[int, ...]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return ()
    return _parse_int_list(name, raw, min_value=1)


def _optional_int(name: str, *, min_value: int = 1) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ConfigError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc
    if parsed < min_value:
        raise ConfigError(f"Environment variable {name} must be >= {min_value}, got: {parsed}")
    return parsed


def _load_legacy() -> LegacyConfig | None:
    guild_ids = _optional_int_list("GUILD_ID")
    if not guild_ids:
        return None
    return LegacyConfig(
        guild_ids=guild_ids,
        update_channel_ids=_optional_int_list("UPDATE_CHANNEL_ID"),
        news_channel_ids=_optional_int_list("NEWS_CHANNEL_ID"),
        allowed_role_ids=_optional_int_list("ALLOWED_ROLE_ID"),
        spreadsheet_id=_optional_str("GOOGLE_SPREADSHEET_ID"),
        sheet_name=_optional_str("GOOGLE_SHEET_NAME"),
        settings_path=Path(_optional_str("SETTINGS_PATH") or DEFAULT_LEGACY_SETTINGS_PATH),
    )


def load_config(dotenv_path: str | os.PathLike[str] | None = None) -> Config:
    """Load and validate configuration from environment variables (and optional .env file)."""
    load_dotenv(dotenv_path=dotenv_path)

    data_source = (os.getenv("DATA_SOURCE", "").strip().lower() or "sheets")
    if data_source not in ("sheets", "google_sheets", "gsheets"):
        raise ConfigError(
            f"DATA_SOURCE={data_source!r} is not supported: the multi-server bot works with Google Sheets only."
        )

    try:
        default_timezone = validate_timezone(os.getenv("TIMEZONE", "").strip() or DEFAULT_TIMEZONE)
    except ValueError as exc:
        raise ConfigError(f"Invalid TIMEZONE value: {exc}") from exc

    sa_file_raw = _optional_str("GOOGLE_SERVICE_ACCOUNT_FILE")
    sa_json = _optional_str("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not sa_file_raw and not sa_json:
        raise ConfigError(
            "Missing Google Sheets credentials: set GOOGLE_SERVICE_ACCOUNT_FILE "
            "or GOOGLE_SERVICE_ACCOUNT_JSON"
        )

    poll_interval = _optional_int(
        "NEWS_POLL_INTERVAL_SECONDS",
        min_value=MIN_NEWS_POLL_INTERVAL_SECONDS,
    )

    return Config(
        discord_token=_require_str("DISCORD_TOKEN"),
        google_service_account_file=Path(sa_file_raw) if sa_file_raw else None,
        google_service_account_json=sa_json,
        database_path=Path(_optional_str("DATABASE_PATH") or DEFAULT_DATABASE_PATH),
        default_timezone=default_timezone,
        news_poll_interval_seconds=poll_interval or DEFAULT_NEWS_POLL_INTERVAL_SECONDS,
        dev_guild_ids=_optional_int_list("DEV_GUILD_ID"),
        legacy=_load_legacy(),
    )

from __future__ import annotations

from pathlib import Path

import pytest

from bot.config import DEFAULT_NEWS_POLL_INTERVAL_SECONDS, ConfigError, load_config

ENV_VARS = (
    "DISCORD_TOKEN",
    "DATA_SOURCE",
    "GOOGLE_SERVICE_ACCOUNT_FILE",
    "GOOGLE_SERVICE_ACCOUNT_JSON",
    "DATABASE_PATH",
    "TIMEZONE",
    "NEWS_POLL_INTERVAL_SECONDS",
    "DEV_GUILD_ID",
    "GUILD_ID",
    "UPDATE_CHANNEL_ID",
    "NEWS_CHANNEL_ID",
    "ALLOWED_ROLE_ID",
    "GOOGLE_SPREADSHEET_ID",
    "GOOGLE_SHEET_NAME",
    "SETTINGS_PATH",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _load(tmp_path: Path):
    empty_env = tmp_path / "empty.env"
    empty_env.write_text("", encoding="utf-8")
    return load_config(dotenv_path=empty_env)


def test_minimal_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "token")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_FILE", "/app/credentials/key.json")
    config = _load(tmp_path)
    assert config.discord_token == "token"
    assert config.google_service_account_file == Path("/app/credentials/key.json")
    assert config.database_path == Path("data/bot.db")
    assert config.default_timezone == "Europe/Warsaw"
    assert config.news_poll_interval_seconds == DEFAULT_NEWS_POLL_INTERVAL_SECONDS
    assert config.dev_guild_ids == ()
    assert config.legacy is None


def test_requires_token_and_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    with pytest.raises(ConfigError, match="DISCORD_TOKEN"):
        _load(tmp_path)

    monkeypatch.setenv("DISCORD_TOKEN", "token")
    monkeypatch.delenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    with pytest.raises(ConfigError, match="credentials"):
        _load(tmp_path)


def test_rejects_notion_and_bad_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "token")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    monkeypatch.setenv("DATA_SOURCE", "notion")
    with pytest.raises(ConfigError, match="Google Sheets only"):
        _load(tmp_path)

    monkeypatch.setenv("DATA_SOURCE", "sheets")
    monkeypatch.setenv("TIMEZONE", "Mars/Olympus")
    with pytest.raises(ConfigError, match="TIMEZONE"):
        _load(tmp_path)

    monkeypatch.setenv("TIMEZONE", "Europe/Kyiv")
    monkeypatch.setenv("NEWS_POLL_INTERVAL_SECONDS", "5")
    with pytest.raises(ConfigError, match="NEWS_POLL_INTERVAL_SECONDS"):
        _load(tmp_path)


def test_legacy_single_server_variables_are_kept_for_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "token")
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "{}")
    monkeypatch.setenv("GUILD_ID", "100")
    monkeypatch.setenv("UPDATE_CHANNEL_ID", "200")
    monkeypatch.setenv("NEWS_CHANNEL_ID", "500, 501")
    monkeypatch.setenv("ALLOWED_ROLE_ID", "300")
    monkeypatch.setenv("GOOGLE_SPREADSHEET_ID", "sheet-123")
    monkeypatch.setenv("GOOGLE_SHEET_NAME", "Задачи")
    monkeypatch.setenv("DEV_GUILD_ID", "999")

    config = _load(tmp_path)
    assert config.dev_guild_ids == (999,)
    assert config.legacy is not None
    assert config.legacy.guild_ids == (100,)
    assert config.legacy.update_channel_ids == (200,)
    assert config.legacy.news_channel_ids == (500, 501)
    assert config.legacy.allowed_role_ids == (300,)
    assert config.legacy.spreadsheet_id == "sheet-123"
    assert config.legacy.sheet_name == "Задачи"

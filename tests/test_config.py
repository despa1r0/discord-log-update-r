from __future__ import annotations

import pytest

from bot.config import ConfigError, DEFAULT_TIMEZONE, load_config


def _set_valid_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "discord-test-token")
    monkeypatch.setenv("GUILD_ID", "123456789012345678")
    monkeypatch.setenv("UPDATE_CHANNEL_ID", "234567890123456789")
    monkeypatch.setenv("ALLOWED_ROLE_ID", "345678901234567890")
    monkeypatch.setenv("NOTION_TOKEN", "secret_notion_test_token")
    monkeypatch.setenv("NOTION_DATA_SOURCE_ID", "00000000-0000-0000-0000-000000000000")
    monkeypatch.delenv("TIMEZONE", raising=False)
    monkeypatch.delenv("NEWS_CHANNEL_ID", raising=False)
    monkeypatch.delenv("NEWS_POLL_INTERVAL_SECONDS", raising=False)


def test_load_config_defaults_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    cfg = load_config(dotenv_path=None)

    assert cfg.discord_token == "discord-test-token"
    assert cfg.guild_id == 123456789012345678
    assert cfg.update_channel_id == 234567890123456789
    assert cfg.allowed_role_id == 345678901234567890
    assert cfg.notion_token == "secret_notion_test_token"
    assert cfg.notion_data_source_id == "00000000-0000-0000-0000-000000000000"
    assert cfg.timezone_name == DEFAULT_TIMEZONE
    assert cfg.timezone.key == DEFAULT_TIMEZONE


def test_load_config_custom_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.setenv("TIMEZONE", "UTC")
    cfg = load_config(dotenv_path=None)
    assert cfg.timezone_name == "UTC"


def test_load_config_missing_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.delenv("NOTION_TOKEN", raising=False)
    with pytest.raises(ConfigError, match="NOTION_TOKEN"):
        load_config(dotenv_path=None)


def test_load_config_invalid_int(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.setenv("GUILD_ID", "not-an-int")
    with pytest.raises(ConfigError, match="GUILD_ID"):
        load_config(dotenv_path=None)


def test_load_config_invalid_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.setenv("TIMEZONE", "Mars/Olympus_Mons")
    with pytest.raises(ConfigError, match="TIMEZONE"):
        load_config(dotenv_path=None)


def test_load_config_optional_news_channel_and_interval(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    cfg_default = load_config(dotenv_path=None)
    assert cfg_default.news_channel_id is None
    assert cfg_default.news_poll_interval_seconds == 60

    monkeypatch.setenv("NEWS_CHANNEL_ID", "444555666777888999")
    monkeypatch.setenv("NEWS_POLL_INTERVAL_SECONDS", "30")
    cfg = load_config(dotenv_path=None)
    assert cfg.news_channel_id == 444555666777888999
    assert cfg.news_poll_interval_seconds == 30

    monkeypatch.setenv("NEWS_POLL_INTERVAL_SECONDS", "5")
    with pytest.raises(ConfigError, match="NEWS_POLL_INTERVAL_SECONDS"):
        load_config(dotenv_path=None)


def test_load_config_multiple_servers_channels_and_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_valid_env(monkeypatch)
    monkeypatch.setenv("GUILD_ID", "111, 222, 111")
    monkeypatch.setenv("UPDATE_CHANNEL_ID", "333,444")
    monkeypatch.setenv("NEWS_CHANNEL_ID", "555, 666")
    monkeypatch.setenv("ALLOWED_ROLE_ID", "777, 888")

    cfg = load_config(dotenv_path=None)
    assert cfg.guild_ids == (111, 222)
    assert cfg.update_channel_ids == (333, 444)
    assert cfg.news_channel_ids == (555, 666)
    assert cfg.allowed_role_ids == (777, 888)

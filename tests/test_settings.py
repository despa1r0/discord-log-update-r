from __future__ import annotations

import json
from pathlib import Path

import pytest

from bot.settings import (
    DEFAULT_ALLOWED_STATUSES,
    GuildSettingsStore,
    load_legacy_settings,
    normalize_greeting,
    normalize_statuses,
)


def _store(tmp_path: Path) -> GuildSettingsStore:
    return GuildSettingsStore(tmp_path / "data" / "bot.db", default_timezone="Europe/Warsaw")


def test_unknown_guild_gets_defaults_without_row(tmp_path: Path) -> None:
    store = _store(tmp_path)
    settings = store.get(111)
    assert settings.guild_id == 111
    assert settings.statuses == DEFAULT_ALLOWED_STATUSES
    assert settings.spreadsheet_id is None
    assert settings.news_ready is False
    assert store.exists(111) is False


def test_guilds_are_isolated_and_persist_across_reopen(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.update(1, spreadsheet_id="sheet-A", news_channel_id=10, update_channel_id=11)
    store.set_statuses(1, ["  Готово ", "На проверке", "Готово", ""])
    store.update(2, spreadsheet_id="sheet-B", timezone="America/New_York")
    store.close()

    reopened = _store(tmp_path)
    first, second = reopened.get(1), reopened.get(2)
    assert first.spreadsheet_id == "sheet-A"
    assert first.statuses == ("Готово", "На проверке")
    assert first.news_ready is True
    assert second.spreadsheet_id == "sheet-B"
    assert second.timezone_name == "America/New_York"
    assert second.statuses == DEFAULT_ALLOWED_STATUSES
    assert [s.guild_id for s in reopened.list_news_ready()] == [1]


def test_update_rejects_bad_values(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.update(1, timezone="Mars/Olympus")
    with pytest.raises(ValueError):
        store.set_statuses(1, ["", " "])
    with pytest.raises(KeyError):
        store.update(1, created_at="x")


def test_news_image_is_per_guild_and_deleted_with_guild(tmp_path: Path) -> None:
    store = _store(tmp_path)
    path_one = store.save_news_image(1, b"png-bytes", ".png")
    store.save_news_image(2, b"jpg-bytes", "jpg")
    assert store.get(1).image_path == path_one
    assert store.get(2).image_path is not None
    assert store.get(1).image_path != store.get(2).image_path

    # Changing extension removes the old file
    new_path = store.save_news_image(1, b"gif-bytes", ".gif")
    assert not path_one.exists()
    assert store.get(1).image_path == new_path

    store.delete(1)
    assert store.exists(1) is False
    assert not new_path.exists()
    assert store.get(2).image_path is not None

    with pytest.raises(ValueError):
        store.save_news_image(2, b"x", ".bmp")


def test_greeting_normalization() -> None:
    assert normalize_greeting("Hi @everyone\\nNew update") == "Hi @everyone\nNew update"
    assert normalize_greeting("-") is None
    assert normalize_greeting("   ") is None
    with pytest.raises(ValueError):
        normalize_greeting("x" * 5000)


def test_load_legacy_settings(tmp_path: Path) -> None:
    (tmp_path / "news_image.png").write_bytes(b"png")
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "allowed_statuses": ["Готово"],
                "news": {"enabled": False, "greeting": "Hi", "image_filename": "news_image.png"},
            }
        ),
        encoding="utf-8",
    )
    legacy = load_legacy_settings(path)
    assert legacy is not None
    assert legacy.statuses == ("Готово",)
    assert legacy.news_enabled is False
    assert legacy.greeting == "Hi"
    assert legacy.image_path == tmp_path / "news_image.png"

    assert load_legacy_settings(tmp_path / "missing.json") is None
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert load_legacy_settings(broken) is None


def test_normalize_statuses_rejects_empty() -> None:
    with pytest.raises(ValueError):
        normalize_statuses(["", "   "])


def test_bug_settings_default_and_old_database_is_migrated(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE guild_settings (guild_id INTEGER PRIMARY KEY, update_channel_id INTEGER, "
        "news_channel_id INTEGER, manager_role_id INTEGER, spreadsheet_id TEXT, sheet_name TEXT, "
        "statuses TEXT NOT NULL, news_enabled INTEGER NOT NULL DEFAULT 1, greeting TEXT, "
        "image_filename TEXT, timezone TEXT NOT NULL, created_at TEXT, updated_at TEXT)"
    )
    conn.execute(
        "INSERT INTO guild_settings (guild_id, spreadsheet_id, statuses, timezone) VALUES (7, 's', '[\"Готово\"]', 'UTC')"
    )
    conn.commit()
    conn.close()

    store = GuildSettingsStore(db_path)
    settings = store.get(7)
    assert settings.spreadsheet_id == "s"
    assert settings.bug_channel_id is None and settings.bug_status == "Новый"
    assert settings.bugs_ready is False

    updated = store.update(7, bug_channel_id=600, bug_status="  Бэклог ")
    assert updated.bugs_ready is True and updated.bug_status == "Бэклог"
    with pytest.raises(ValueError):
        store.update(7, bug_status="   ")
    store.close()

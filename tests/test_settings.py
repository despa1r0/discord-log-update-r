from __future__ import annotations

from pathlib import Path

import pytest

from bot.settings import DEFAULT_ALLOWED_STATUSES, SettingsStore, normalize_statuses


def test_default_statuses_are_review_and_done(tmp_path: Path) -> None:
    store = SettingsStore(tmp_path / "settings.json")
    assert store.get_statuses() == ("На проверке", "Готово")
    assert store.get_statuses() == DEFAULT_ALLOWED_STATUSES


def test_settings_store_persists_across_reloads(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "settings.json"
    store = SettingsStore(path)

    saved = store.set_statuses(["  Готово ", "На проверке", "Готово", ""])
    assert saved == ("Готово", "На проверке")
    assert path.exists()

    reloaded = SettingsStore(path)
    assert reloaded.get_statuses() == ("Готово", "На проверке")


def test_settings_store_handles_corrupted_file(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    path.write_text("{not valid json", encoding="utf-8")

    store = SettingsStore(path)
    assert store.get_statuses() == DEFAULT_ALLOWED_STATUSES


def test_normalize_statuses_rejects_empty() -> None:
    with pytest.raises(ValueError):
        normalize_statuses(["", "   "])


def test_news_settings_greeting_image_and_enabled_persist(tmp_path: Path) -> None:
    path = tmp_path / "settings.json"
    store = SettingsStore(path)

    assert store.get_news_settings().enabled is True
    assert store.get_news_settings().greeting is None
    assert store.get_news_image_path() is None

    store.set_news_greeting("Привет, @everyone!\\nНовое обновление:")
    saved_path = store.save_news_image(b"\x89PNG\r\n\x1a\nfake", ".png")
    store.set_news_enabled(False)

    assert saved_path.is_file()

    reloaded = SettingsStore(path)
    news = reloaded.get_news_settings()
    assert news.greeting == "Привет, @everyone!\nНовое обновление:"
    assert news.enabled is False
    assert reloaded.get_news_image_path() == saved_path

    # Switching image extension cleans up old file
    new_path = reloaded.save_news_image(b"\xff\xd8\xffjpeg", ".jpg")
    assert new_path.is_file()
    assert not saved_path.exists()

    # Clearing greeting with '-' and clearing image
    reloaded.set_news_greeting("-")
    reloaded.clear_news_image()
    assert reloaded.get_news_settings().greeting is None
    assert reloaded.get_news_image_path() is None
    assert not new_path.exists()

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_ALLOWED_STATUSES: tuple[str, ...] = ("На проверке", "Готово")
ALLOWED_IMAGE_EXTENSIONS: frozenset[str] = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif"})
MAX_GREETING_LENGTH = 1900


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


@dataclass(frozen=True, slots=True)
class NewsSettings:
    """Persisted settings for automated news publishing."""

    enabled: bool = True
    greeting: str | None = None
    image_filename: str | None = None


class SettingsStore:
    """JSON-backed persistent store for runtime bot settings."""

    def __init__(
        self,
        path: Path,
        default_statuses: Sequence[str] = DEFAULT_ALLOWED_STATUSES,
    ) -> None:
        self._path = path
        self._default_statuses = normalize_statuses(default_statuses)
        self._allowed_statuses: tuple[str, ...] = self._default_statuses
        self._news: NewsSettings = NewsSettings()
        self._load()

    @property
    def path(self) -> Path:
        return self._path

    def get_statuses(self) -> tuple[str, ...]:
        return self._allowed_statuses

    def set_statuses(self, statuses: Sequence[str]) -> tuple[str, ...]:
        normalized = normalize_statuses(statuses)
        self._save(normalized, self._news)
        self._allowed_statuses = normalized
        logger.info("Updated allowed Notion statuses to: %s", ", ".join(normalized))
        return normalized

    def get_news_settings(self) -> NewsSettings:
        return self._news

    def get_news_image_path(self) -> Path | None:
        filename = self._news.image_filename
        if not filename:
            return None
        candidate = self._path.parent / filename
        if candidate.is_file():
            return candidate
        return None

    def set_news_greeting(self, greeting: str | None) -> NewsSettings:
        if greeting is None:
            cleaned: str | None = None
        else:
            # Support literal '\n' escape sequences entered in slash command input
            normalized = greeting.replace("\\n", "\n").strip()
            if not normalized or normalized == "-":
                cleaned = None
            else:
                if len(normalized) > MAX_GREETING_LENGTH:
                    raise ValueError(
                        f"Приветствие слишком длинное ({len(normalized)} симв., максимум {MAX_GREETING_LENGTH})."
                    )
                cleaned = normalized

        updated = NewsSettings(
            enabled=self._news.enabled,
            greeting=cleaned,
            image_filename=self._news.image_filename,
        )
        self._save(self._allowed_statuses, updated)
        self._news = updated
        logger.info("Updated news greeting (configured=%s).", cleaned is not None)
        return updated

    def set_news_enabled(self, enabled: bool) -> NewsSettings:
        updated = NewsSettings(
            enabled=bool(enabled),
            greeting=self._news.greeting,
            image_filename=self._news.image_filename,
        )
        self._save(self._allowed_statuses, updated)
        self._news = updated
        logger.info("Updated news auto-posting enabled=%s.", updated.enabled)
        return updated

    def save_news_image(self, image_bytes: bytes, extension: str) -> Path:
        ext = extension.lower()
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"Неподдерживаемый формат изображения ({ext}). Разрешены: PNG, JPG, WEBP, GIF."
            )
        if not image_bytes:
            raise ValueError("Файл изображения пуст.")

        self._path.parent.mkdir(parents=True, exist_ok=True)
        filename = f"news_image{ext}"
        target_path = self._path.parent / filename

        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._path.parent),
            prefix=".news-image-",
            suffix=ext,
        )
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

        # Remove previous image file if extension changed
        old_filename = self._news.image_filename
        if old_filename and old_filename != filename:
            old_path = self._path.parent / old_filename
            try:
                old_path.unlink(missing_ok=True)
            except OSError:
                pass

        updated = NewsSettings(
            enabled=self._news.enabled,
            greeting=self._news.greeting,
            image_filename=filename,
        )
        self._save(self._allowed_statuses, updated)
        self._news = updated
        logger.info("Saved news banner image to %s (%d bytes).", target_path, len(image_bytes))
        return target_path

    def clear_news_image(self) -> NewsSettings:
        old_filename = self._news.image_filename
        updated = NewsSettings(
            enabled=self._news.enabled,
            greeting=self._news.greeting,
            image_filename=None,
        )
        self._save(self._allowed_statuses, updated)
        self._news = updated

        if old_filename:
            try:
                (self._path.parent / old_filename).unlink(missing_ok=True)
            except OSError:
                pass
        logger.info("Cleared news banner image.")
        return updated

    def _load(self) -> None:
        if not self._path.exists():
            return

        try:
            raw_text = self._path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Could not read settings file %s (%s); using defaults.",
                self._path,
                exc,
            )
            return

        if not isinstance(data, dict):
            return

        raw_statuses = data.get("allowed_statuses")
        if isinstance(raw_statuses, list) and all(isinstance(s, str) for s in raw_statuses):
            try:
                self._allowed_statuses = normalize_statuses(raw_statuses)
                logger.info(
                    "Loaded allowed Notion statuses from %s: %s",
                    self._path,
                    ", ".join(self._allowed_statuses),
                )
            except ValueError:
                pass

        raw_news = data.get("news")
        if isinstance(raw_news, dict):
            enabled = raw_news.get("enabled")
            greeting = raw_news.get("greeting")
            image_filename = raw_news.get("image_filename")
            self._news = NewsSettings(
                enabled=enabled if isinstance(enabled, bool) else True,
                greeting=greeting if isinstance(greeting, str) and greeting.strip() else None,
                image_filename=(
                    Path(image_filename).name
                    if isinstance(image_filename, str) and image_filename.strip()
                    else None
                ),
            )

    def _save(self, statuses: tuple[str, ...], news: NewsSettings) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "allowed_statuses": list(statuses),
            "news": {
                "enabled": news.enabled,
                "greeting": news.greeting,
                "image_filename": news.image_filename,
            },
        }
        serialized = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"

        fd, tmp_name = tempfile.mkstemp(
            dir=str(self._path.parent),
            prefix=".settings-",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
            os.replace(tmp_name, self._path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

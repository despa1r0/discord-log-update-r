from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from .models import Task


class DataSourceError(Exception):
    """Base error raised when a backing task source (Google Sheets) fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code

    def user_message(self) -> str:
        """Return a safe, concise Russian error description for Discord responses."""
        if self.status_code is not None:
            return f"Ошибка источника данных (HTTP {self.status_code}). Подробности в логах."
        return "Не удалось связаться с источником данных (сетевая ошибка или тайм-аут)."


class TaskSource(Protocol):
    """Abstract async source of tasks for update logs and automated news."""

    source_name: str

    async def fetch_pending_tasks(self, allowed_statuses: Sequence[str]) -> list[Task]: ...

    async def fetch_available_statuses(self) -> list[str]: ...

    async def mark_tasks_released(
        self,
        tasks: Sequence[Task],
        release_label: str,
    ) -> list[tuple[Task, DataSourceError]]: ...

    async def append_task(
        self,
        *,
        title: str,
        details: str,
        reporter: str,
        status: str,
        task_type: str,
        updated_at: str,
    ) -> str: ...

    async def aclose(self) -> None: ...

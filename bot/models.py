from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NotionTask:
    """A single Notion task eligible for inclusion in an update log."""

    page_id: str
    display_id: str
    id_number: int | None
    title: str
    task_type: str | None
    player_note: str


@dataclass(frozen=True, slots=True)
class UpdateLine:
    """A formatted changelog item, linked to all underlying Notion tasks."""

    emoji: str
    group_label: str
    text: str
    formatted: str
    tasks: tuple[NotionTask, ...]


@dataclass(frozen=True, slots=True)
class UpdateBatch:
    """Prepared update log ready for preview and publishing."""

    title: str
    lines: tuple[UpdateLine, ...]
    tasks: tuple[NotionTask, ...]

    @property
    def task_ids(self) -> list[str]:
        return [task.display_id for task in self.tasks]

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import discord

from .models import NotionTask, UpdateBatch, UpdateLine

# Group order and emoji mapping per specification
TYPE_ORDER_AND_EMOJI: dict[str, tuple[int, str]] = {
    "Фича": (0, "🆕"),
    "Баланс": (1, "⚖️"),
    "Баг": (2, "🐛"),
}
DEFAULT_GROUP: tuple[int, str] = (3, "✨")

# Discord embed limits
MAX_EMBED_TITLE = 256
MAX_EMBED_DESCRIPTION = 4096
MAX_EMBED_FOOTER = 2048
MAX_EMBEDS_PER_MESSAGE = 10
MAX_TOTAL_EMBED_CHARS = 6000

EMBED_COLOR = discord.Color.from_rgb(88, 101, 242)


class EmbedLimitError(ValueError):
    """Raised when update content exceeds Discord embed limits for a single message."""


def resolve_title(raw_title: str | None, now: datetime) -> str:
    """Resolve optional /update title parameter, defaulting to 'Update DD.MM'."""
    if raw_title is not None:
        cleaned = raw_title.strip()
        if cleaned:
            if len(cleaned) > MAX_EMBED_TITLE:
                raise EmbedLimitError(
                    f"Заголовок слишком длинный ({len(cleaned)} симв., максимум {MAX_EMBED_TITLE})."
                )
            return cleaned
    return now.strftime("Update %d.%m")


def format_release_label(title: str, published_at: datetime) -> str:
    """Build the Notion 'Релиз' label: '<title> · <YYYY-MM-DD HH:MM>'."""
    return f"{title} · {published_at.strftime('%Y-%m-%d %H:%M')}"


def clean_player_note(raw: str) -> str:
    """Trim surrounding whitespace and a single trailing period."""
    text = raw.strip()
    if text.endswith(".") and not text.endswith("..."):
        text = text[:-1].rstrip()
    return text


def _group_and_emoji(task_type: str | None) -> tuple[int, str]:
    if task_type is None:
        return DEFAULT_GROUP
    return TYPE_ORDER_AND_EMOJI.get(task_type.strip(), DEFAULT_GROUP)


def _task_sort_key(task: NotionTask) -> tuple[int, int, int, str, str]:
    group_rank, _ = _group_and_emoji(task.task_type)
    has_no_number = 0 if task.id_number is not None else 1
    number_val = task.id_number if task.id_number is not None else 0
    return (group_rank, has_no_number, number_val, task.display_id, task.page_id)


def build_update_batch(title: str, tasks: Sequence[NotionTask]) -> UpdateBatch:
    """Group, sort, clean, and deduplicate Notion tasks into an UpdateBatch."""
    sorted_tasks = sorted(tasks, key=_task_sort_key)

    grouped_tasks_by_line: dict[str, tuple[str, str, list[NotionTask]]] = {}
    included_tasks: list[NotionTask] = []

    for task in sorted_tasks:
        cleaned_text = clean_player_note(task.player_note)
        if not cleaned_text:
            continue

        _, emoji = _group_and_emoji(task.task_type)
        formatted_line = f"{emoji} {cleaned_text}"

        included_tasks.append(task)
        if formatted_line in grouped_tasks_by_line:
            grouped_tasks_by_line[formatted_line][2].append(task)
        else:
            grouped_tasks_by_line[formatted_line] = (emoji, cleaned_text, [task])

    lines = tuple(
        UpdateLine(
            emoji=emoji,
            text=text,
            formatted=formatted_line,
            tasks=tuple(line_tasks),
        )
        for formatted_line, (emoji, text, line_tasks) in grouped_tasks_by_line.items()
    )

    return UpdateBatch(
        title=title,
        lines=lines,
        tasks=tuple(included_tasks),
    )


def _chunk_lines(lines: Sequence[str], max_chunk_chars: int = MAX_EMBED_DESCRIPTION) -> list[str]:
    """Pack changelog lines into description chunks not exceeding max_chunk_chars."""
    chunks: list[str] = []
    current_lines: list[str] = []
    current_len = 0

    for line in lines:
        if len(line) > max_chunk_chars:
            raise EmbedLimitError(
                f"Одна из строк превышает лимит Discord в {max_chunk_chars} символов."
            )

        separator_len = 1 if current_lines else 0
        if current_lines and current_len + separator_len + len(line) > max_chunk_chars:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_len = len(line)
        else:
            current_lines.append(line)
            current_len += separator_len + len(line)

    if current_lines:
        chunks.append("\n".join(current_lines))

    return chunks


def _build_preview_footer(task_ids: Sequence[str], max_len: int) -> str | None:
    if not task_ids or max_len <= 0:
        return None

    prefix = f"Задачи ({len(task_ids)}): "
    full_text = prefix + ", ".join(task_ids)
    if len(full_text) <= max_len:
        return full_text

    # Truncate gracefully if there are many IDs or tight total embed budget
    if len(prefix) + 5 > max_len:
        return f"Задачи: {len(task_ids)}"[:max_len]

    shown: list[str] = []
    for idx, task_id in enumerate(task_ids):
        remaining = len(task_ids) - (idx + 1)
        suffix = f" … (+{remaining})" if remaining > 0 else ""
        candidate = prefix + ", ".join([*shown, task_id]) + suffix
        if len(candidate) > max_len:
            break
        shown.append(task_id)

    if not shown:
        return f"Задачи: {len(task_ids)}"[:max_len]

    omitted = len(task_ids) - len(shown)
    if omitted > 0:
        return prefix + ", ".join(shown) + f" … (+{omitted})"
    return prefix + ", ".join(shown)


def build_embeds(
    batch: UpdateBatch,
    *,
    include_preview_footer: bool,
    image_url: str | None = None,
) -> list[discord.Embed]:
    """Build 1..10 Discord embeds for either preview or public announcement."""
    if not batch.lines:
        raise ValueError("Cannot build embeds for an empty UpdateBatch")

    if len(batch.title) > MAX_EMBED_TITLE:
        raise EmbedLimitError(
            f"Заголовок слишком длинный ({len(batch.title)} симв., максимум {MAX_EMBED_TITLE})."
        )

    chunks = _chunk_lines([line.formatted for line in batch.lines], MAX_EMBED_DESCRIPTION)
    if len(chunks) > MAX_EMBEDS_PER_MESSAGE:
        raise EmbedLimitError(
            f"Апдейт-лог не помещается в одно сообщение Discord "
            f"(требуется {len(chunks)} embed, максимум {MAX_EMBEDS_PER_MESSAGE})."
        )

    base_total_chars = len(batch.title) + sum(len(chunk) for chunk in chunks)
    if base_total_chars > MAX_TOTAL_EMBED_CHARS:
        raise EmbedLimitError(
            f"Суммарный размер апдейт-лога ({base_total_chars} симв.) превышает "
            f"лимит Discord для одного сообщения ({MAX_TOTAL_EMBED_CHARS} симв.)."
        )

    embeds: list[discord.Embed] = []
    for idx, description in enumerate(chunks):
        embed = discord.Embed(
            title=batch.title if idx == 0 else None,
            description=description,
            color=EMBED_COLOR,
        )
        embeds.append(embed)

    if image_url:
        embeds[-1].set_image(url=image_url)

    if include_preview_footer:
        remaining_budget = min(MAX_EMBED_FOOTER, MAX_TOTAL_EMBED_CHARS - base_total_chars)
        footer_text = _build_preview_footer(batch.task_ids, remaining_budget)
        if footer_text:
            embeds[-1].set_footer(text=footer_text)

    return embeds

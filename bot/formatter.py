from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import discord

from .models import Task, UpdateBatch, UpdateLine

# Group order, emoji, and section title per specification
TYPE_ORDER_AND_META: dict[str, tuple[int, str, str]] = {
    "Фича": (0, "🆕", "New"),
    "Баланс": (1, "⚖️", "Balance"),
    "Баг": (2, "🐛", "Bug Fixes"),
}
DEFAULT_GROUP: tuple[int, str, str] = (3, "✨", "Other")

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
    """Build the 'Релиз' label: '<title> · <YYYY-MM-DD HH:MM>'."""
    return f"{title} · {published_at.strftime('%Y-%m-%d %H:%M')}"


def clean_player_note(raw: str) -> str:
    """Trim surrounding whitespace and a single trailing period."""
    text = raw.strip()
    if text.endswith(".") and not text.endswith("..."):
        text = text[:-1].rstrip()
    return text


def _split_note_items(raw: str) -> list[str]:
    """Split multi-line player notes into clean individual bullet items."""
    items: list[str] = []
    for raw_line in raw.replace("\r\n", "\n").split("\n"):
        cleaned = clean_player_note(raw_line.lstrip("•-*–— \t"))
        if cleaned:
            items.append(cleaned)
    return items


def _group_meta(task_type: str | None) -> tuple[int, str, str]:
    if task_type is None:
        return DEFAULT_GROUP
    return TYPE_ORDER_AND_META.get(task_type.strip(), DEFAULT_GROUP)


def _task_sort_key(task: Task) -> tuple[int, int, int, str, str]:
    group_rank, _, _ = _group_meta(task.task_type)
    has_no_number = 0 if task.id_number is not None else 1
    number_val = task.id_number if task.id_number is not None else 0
    return (group_rank, has_no_number, number_val, task.display_id, task.page_id)


def build_update_batch(title: str, tasks: Sequence[Task]) -> UpdateBatch:
    """Group, sort, clean, and deduplicate tasks into an UpdateBatch."""
    sorted_tasks = sorted(tasks, key=_task_sort_key)

    # Key: (emoji, group_label, cleaned_text) -> list of underlying tasks
    grouped_tasks_by_item: dict[tuple[str, str, str], list[Task]] = {}
    included_tasks: list[Task] = []
    included_page_ids: set[str] = set()

    for task in sorted_tasks:
        items = _split_note_items(task.player_note)
        if not items:
            continue

        _, emoji, group_label = _group_meta(task.task_type)
        if task.page_id not in included_page_ids:
            included_page_ids.add(task.page_id)
            included_tasks.append(task)

        for cleaned_text in items:
            key = (emoji, group_label, cleaned_text)
            if key in grouped_tasks_by_item:
                if task not in grouped_tasks_by_item[key]:
                    grouped_tasks_by_item[key].append(task)
            else:
                grouped_tasks_by_item[key] = [task]

    lines = tuple(
        UpdateLine(
            emoji=emoji,
            group_label=group_label,
            text=cleaned_text,
            formatted=f"### • {cleaned_text}",
            tasks=tuple(line_tasks),
        )
        for (emoji, group_label, cleaned_text), line_tasks in grouped_tasks_by_item.items()
    )

    return UpdateBatch(
        title=title,
        lines=lines,
        tasks=tuple(included_tasks),
    )


def _fits_one_message(batch: UpdateBatch, image_url: str | None) -> bool:
    try:
        build_embeds(batch, include_preview_footer=False, image_url=image_url)
    except EmbedLimitError:
        return False
    return True


def split_update_batches(
    title: str,
    tasks: Sequence[Task],
    *,
    image_url: str | None = None,
) -> tuple[list[UpdateBatch], list[Task]]:
    """Split tasks into consecutive batches that each fit into one Discord message.

    Returns (batches, oversized): `oversized` are tasks whose note alone is too long for a message.
    When more than one batch is needed, titles get a " (1/N)" suffix.
    """
    whole = build_update_batch(title, tasks)
    if not whole.lines:
        return [], []
    if _fits_one_message(whole, image_url):
        return [whole], []

    # Reserve room for the " (NN/NN)" suffix while packing
    probe_title = f"{title} (99/99)"
    groups: list[list[Task]] = []
    oversized: list[Task] = []
    current: list[Task] = []
    for task in whole.tasks:
        candidate = [*current, task]
        if _fits_one_message(build_update_batch(probe_title, candidate), image_url):
            current = candidate
            continue
        if not _fits_one_message(build_update_batch(probe_title, [task]), image_url):
            oversized.append(task)
            continue
        groups.append(current)
        current = [task]
    if current:
        groups.append(current)

    total = len(groups)
    batches = [
        build_update_batch(f"{title} ({index}/{total})" if total > 1 else title, group)
        for index, group in enumerate(groups, start=1)
    ]
    return batches, oversized


# Sections offered by the manual /patch_note form: (task type, form label, placeholder)
MANUAL_SECTIONS: tuple[tuple[str | None, str, str], ...] = (
    ("Фича", "🆕 New — новое", "Каждая строка — отдельный пункт"),
    ("Баланс", "⚖️ Balance — баланс", "Каждая строка — отдельный пункт"),
    ("Баг", "🐛 Bug Fixes — исправления", "Каждая строка — отдельный пункт"),
    (None, "✨ Other — прочее", "Каждая строка — отдельный пункт"),
)


def build_manual_batch(title: str, sections: Sequence[tuple[str | None, str]]) -> UpdateBatch:
    """Build an UpdateBatch from manually written section texts (one bullet per line).

    The returned batch has no linked tasks, so publishing it never touches the data source.
    """
    pseudo_tasks = [
        Task(
            page_id=f"manual-{idx}",
            display_id=f"MANUAL-{idx}",
            id_number=idx,
            title="",
            task_type=task_type,
            player_note=text,
        )
        for idx, (task_type, text) in enumerate(sections, start=1)
        if text and text.strip()
    ]
    batch = build_update_batch(title, pseudo_tasks)
    return UpdateBatch(title=batch.title, lines=batch.lines, tasks=())


def _render_markdown_blocks(batch: UpdateBatch) -> list[str]:
    """Render title, section headers (##), and enlarged bullet items (### •) as ordered blocks."""
    sections: list[tuple[str, list[str]]] = []
    current_header: str | None = None
    current_items: list[str] = []

    for line in batch.lines:
        header = f"## {line.emoji} {line.group_label}"
        if header != current_header:
            if current_header is not None:
                sections.append((current_header, current_items))
            current_header = header
            current_items = [line.formatted]
        else:
            current_items.append(line.formatted)

    if current_header is not None:
        sections.append((current_header, current_items))

    blocks: list[str] = [f"# {batch.title}"]
    for header, items in sections:
        # Keep the section header paired with its first item so a heading is never orphaned
        first_pair = f"{header}\n{items[0]}"
        blocks.append("")  # Visual blank line before each section
        blocks.append(first_pair)
        blocks.extend(items[1:])

    return blocks


def _chunk_blocks(blocks: Sequence[str], max_chunk_chars: int = MAX_EMBED_DESCRIPTION) -> list[str]:
    """Pack rendered markdown blocks into embed descriptions <= max_chunk_chars."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0

    for block in blocks:
        if len(block) > max_chunk_chars:
            raise EmbedLimitError(
                f"Одна из строк превышает лимит Discord в {max_chunk_chars} символов."
            )

        # Avoid leading empty separator lines at the start of a new embed
        if block == "" and not current:
            continue

        separator_len = 1 if current else 0
        if current and current_len + separator_len + len(block) > max_chunk_chars:
            # Drop trailing blank line before flushing chunk
            while current and current[-1] == "":
                current.pop()
            if current:
                chunks.append("\n".join(current))
            if block == "":
                current = []
                current_len = 0
            else:
                current = [block]
                current_len = len(block)
        else:
            current.append(block)
            current_len += separator_len + len(block)

    while current and current[-1] == "":
        current.pop()
    if current:
        chunks.append("\n".join(current))

    return chunks


def _build_preview_footer(task_ids: Sequence[str], max_len: int) -> str | None:
    if not task_ids or max_len <= 0:
        return None

    prefix = f"Задачи ({len(task_ids)}): "
    full_text = prefix + ", ".join(task_ids)
    if len(full_text) <= max_len:
        return full_text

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
    """Build 1..10 Discord embeds with large Markdown headings and grouped subsections."""
    if not batch.lines:
        raise ValueError("Cannot build embeds for an empty UpdateBatch")

    if len(batch.title) > MAX_EMBED_TITLE:
        raise EmbedLimitError(
            f"Заголовок слишком длинный ({len(batch.title)} симв., максимум {MAX_EMBED_TITLE})."
        )

    blocks = _render_markdown_blocks(batch)
    chunks = _chunk_blocks(blocks, MAX_EMBED_DESCRIPTION)
    if len(chunks) > MAX_EMBEDS_PER_MESSAGE:
        raise EmbedLimitError(
            f"Апдейт-лог не помещается в одно сообщение Discord "
            f"(требуется {len(chunks)} embed, максимум {MAX_EMBEDS_PER_MESSAGE})."
        )

    base_total_chars = sum(len(chunk) for chunk in chunks)
    if base_total_chars > MAX_TOTAL_EMBED_CHARS:
        raise EmbedLimitError(
            f"Суммарный размер апдейт-лога ({base_total_chars} симв.) превышает "
            f"лимит Discord для одного сообщения ({MAX_TOTAL_EMBED_CHARS} симв.)."
        )

    embeds: list[discord.Embed] = [
        discord.Embed(description=description, color=EMBED_COLOR) for description in chunks
    ]

    if image_url:
        embeds[-1].set_image(url=image_url)

    if include_preview_footer:
        remaining_budget = min(MAX_EMBED_FOOTER, MAX_TOTAL_EMBED_CHARS - base_total_chars)
        footer_text = _build_preview_footer(batch.task_ids, remaining_budget)
        if footer_text:
            embeds[-1].set_footer(text=footer_text)

    return embeds

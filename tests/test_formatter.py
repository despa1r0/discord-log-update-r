from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from bot.formatter import (
    EmbedLimitError,
    MAX_EMBED_DESCRIPTION,
    build_embeds,
    build_update_batch,
    clean_player_note,
    format_release_label,
    resolve_title,
)
from bot.models import Task


def _task(
    number: int,
    note: str,
    task_type: str | None = "Фича",
) -> Task:
    return Task(
        page_id=f"page-{number}",
        display_id=f"PYA-{number}",
        id_number=number,
        title=f"Task {number}",
        task_type=task_type,
        player_note=note,
    )


def test_resolve_title_default_and_custom() -> None:
    tz = ZoneInfo("Europe/Warsaw")
    now = datetime(2026, 4, 7, 15, 30, tzinfo=tz)

    assert resolve_title(None, now) == "Update 07.04"
    assert resolve_title("   ", now) == "Update 07.04"
    assert resolve_title("  Update 1.5  ", now) == "Update 1.5"

    with pytest.raises(EmbedLimitError):
        resolve_title("A" * 257, now)


def test_format_release_label() -> None:
    tz = ZoneInfo("Europe/Warsaw")
    dt = datetime(2026, 12, 14, 19, 5, tzinfo=tz)
    assert format_release_label("Update 14.12", dt) == "Update 14.12 · 2026-12-14 19:05"


def test_clean_player_note() -> None:
    assert clean_player_note("  Drop chances are now shown for every filament.  ") == (
        "Drop chances are now shown for every filament"
    )
    assert clean_player_note("Coming soon...") == "Coming soon..."
    assert clean_player_note("   .  ") == ""
    assert clean_player_note("   ") == ""


def test_grouping_sorting_multiline_and_deduplication() -> None:
    tasks = [
        _task(20, "Updated community guidelines.", "Правила Roblox"),
        _task(10, "Fixed lag on spawn.", "Баг"),
        _task(2, "Fixed lag on spawn", "Баг"),  # Duplicate of PYA-10 after cleaning
        _task(15, "- New filament rarities added.\n- Bonus print slot.", "Фича"),
        _task(3, "Drop chances are now shown for every filament.", "Фича"),
        _task(8, "Adjusted printer speed.", "Баланс"),
        _task(1, "Added FAQ hints.", "Вопрос"),
        _task(5, "General polish.", None),
        _task(99, "   .   ", "Фича"),  # Empty after cleaning -> ignored
    ]

    batch = build_update_batch("Update 14.12", tasks)

    assert [(line.emoji, line.group_label, line.formatted) for line in batch.lines] == [
        ("🆕", "New", "### • Drop chances are now shown for every filament"),
        ("🆕", "New", "### • New filament rarities added"),
        ("🆕", "New", "### • Bonus print slot"),
        ("⚖️", "Balance", "### • Adjusted printer speed"),
        ("🐛", "Bug Fixes", "### • Fixed lag on spawn"),
        ("✨", "Other", "### • Added FAQ hints"),
        ("✨", "Other", "### • General polish"),
        ("✨", "Other", "### • Updated community guidelines"),
    ]
    # Duplicate bug tasks PYA-2 and PYA-10 must both be tracked for Notion release marking
    assert batch.task_ids == [
        "PYA-3",
        "PYA-15",
        "PYA-8",
        "PYA-2",
        "PYA-10",
        "PYA-1",
        "PYA-5",
        "PYA-20",
    ]
    bug_line = next(line for line in batch.lines if line.emoji == "🐛")
    assert [t.display_id for t in bug_line.tasks] == ["PYA-2", "PYA-10"]


def test_build_embeds_preview_vs_public_with_large_markdown_headings() -> None:
    tasks = [
        _task(3, "Drop chances are now shown for every filament.", "Фича"),
        _task(7, "Fixed printer crash.", "Баг"),
    ]
    batch = build_update_batch("Update 14.12", tasks)

    preview = build_embeds(batch, include_preview_footer=True)
    assert len(preview) == 1
    assert preview[0].description == (
        "# Update 14.12\n\n"
        "## 🆕 New\n"
        "### • Drop chances are now shown for every filament\n\n"
        "## 🐛 Bug Fixes\n"
        "### • Fixed printer crash"
    )
    assert preview[0].footer.text == "Задачи (2): PYA-3, PYA-7"

    public = build_embeds(batch, include_preview_footer=False, image_url="attachment://news_image.png")
    assert len(public) == 1
    assert public[0].footer.text is None
    assert public[0].image.url == "attachment://news_image.png"
    assert "PYA-" not in (public[0].description or "")


def test_build_embeds_splits_over_4096_chars() -> None:
    # 24 unique lines of ~205 chars each -> splits cleanly into 2 embeds (<= 6000 total)
    tasks = [
        _task(i, f"Feature number {i:02d}: " + ("x" * 180), "Фича")
        for i in range(1, 25)
    ]
    batch = build_update_batch("Update 14.12", tasks)

    public_embeds = build_embeds(batch, include_preview_footer=False)
    assert len(public_embeds) == 2
    assert public_embeds[0].description is not None
    assert public_embeds[0].description.startswith("# Update 14.12\n\n## 🆕 New\n")
    for embed in public_embeds:
        assert embed.description is not None
        assert len(embed.description) <= MAX_EMBED_DESCRIPTION

    preview_embeds = build_embeds(batch, include_preview_footer=True)
    assert len(preview_embeds) == 2
    assert preview_embeds[0].footer.text is None
    assert preview_embeds[1].footer.text is not None
    assert "PYA-1" in preview_embeds[1].footer.text


def test_build_embeds_raises_when_exceeding_6000_total_chars() -> None:
    tasks = [
        _task(i, f"Feature {i:02d}: " + ("y" * 200), "Фича")
        for i in range(1, 35)
    ]
    batch = build_update_batch("Update 14.12", tasks)
    with pytest.raises(EmbedLimitError):
        build_embeds(batch, include_preview_footer=False)


def test_build_manual_batch_groups_sections_and_has_no_tasks() -> None:
    from bot.formatter import build_manual_batch

    batch = build_manual_batch(
        "Hotfix",
        [(None, "Misc tweak"), ("Баг", "Fixed crash.\n\n• Fixed lag"), ("Фича", "New pets"), ("Баланс", " ")],
    )
    assert batch.tasks == ()
    assert [(line.group_label, line.text) for line in batch.lines] == [
        ("New", "New pets"),
        ("Bug Fixes", "Fixed crash"),
        ("Bug Fixes", "Fixed lag"),
        ("Other", "Misc tweak"),
    ]


def test_split_update_batches_keeps_small_batch_whole_and_splits_large_one() -> None:
    from bot.formatter import build_embeds, split_update_batches

    small = [Task("p-1", "PYA-1", 1, "T1", "Фича", "Short note.")]
    batches, oversized = split_update_batches("Update 17.12", small)
    assert [b.title for b in batches] == ["Update 17.12"] and oversized == []

    many = [Task(f"p-{i}", f"PYA-{i}", i, f"T{i}", "Баг", f"Fix {i} " + "y" * 500) for i in range(1, 26)]
    too_long = Task("p-big", "PYA-99", 99, "Big", "Фича", "z" * 5000)
    batches, oversized = split_update_batches("Update 17.12", [*many, too_long])
    assert oversized == [too_long]
    assert len(batches) > 1
    assert batches[0].title == f"Update 17.12 (1/{len(batches)})"
    for batch in batches:
        build_embeds(batch, include_preview_footer=False)  # each fits in one message
    covered = sorted(task.display_id for batch in batches for task in batch.tasks)
    assert covered == sorted(task.display_id for task in many)

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import discord

from bot.config import Config
from bot.discord_bot import ManualPatchModal, PreviewView, StatusSelectView, UpdateLoggerBot
from bot.formatter import build_manual_batch, build_update_batch
from bot.models import NotionTask
from bot.notion import NotionAPIError
from bot.settings import SettingsStore


def _make_config(
    tmp_path: Path | None = None,
    *,
    guild_ids: tuple[int, ...] = (100,),
    update_channel_ids: tuple[int, ...] = (200,),
    allowed_role_ids: tuple[int, ...] = (300,),
    news_channel_ids: tuple[int, ...] = (),
) -> Config:
    settings_path = (tmp_path / "settings.json") if tmp_path else Path("data/test_settings.json")
    return Config(
        discord_token="test-token",
        guild_ids=guild_ids,
        update_channel_ids=update_channel_ids,
        allowed_role_ids=allowed_role_ids,
        timezone_name="Europe/Warsaw",
        timezone=ZoneInfo("Europe/Warsaw"),
        data_source="sheets",
        google_spreadsheet_id="sheet-123",
        settings_path=settings_path,
        news_channel_ids=news_channel_ids,
    )


def _make_member(user_id: int, role_ids: list[int]) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    member.__str__ = lambda self: f"user#{user_id}"
    return member


def _make_interaction(member: discord.Member, *, guild_id: int = 100) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = member
    interaction.guild_id = guild_id
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = False
    interaction.response.send_message = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock(spec=discord.WebhookMessage))
    return interaction


def test_update_command_denies_user_without_role() -> None:
    async def _run() -> None:
        notion = MagicMock()
        notion.fetch_pending_tasks = AsyncMock()
        bot = UpdateLoggerBot(_make_config(), notion)

        interaction = _make_interaction(_make_member(1, [999]))
        await bot.handle_update_command(interaction, None)

        interaction.response.send_message.assert_awaited_once()
        _, kwargs = interaction.response.send_message.call_args
        assert kwargs["ephemeral"] is True
        notion.fetch_pending_tasks.assert_not_awaited()

    asyncio.run(_run())


def test_update_command_empty_tasks_message(tmp_path: Path) -> None:
    async def _run() -> None:
        source = MagicMock()
        source.source_name = "Google Sheets"
        source.fetch_pending_tasks = AsyncMock(return_value=[])
        cfg = _make_config(tmp_path)
        settings = SettingsStore(cfg.settings_path)
        bot = UpdateLoggerBot(cfg, source, settings=settings)

        interaction = _make_interaction(_make_member(1, [300]))
        await bot.handle_update_command(interaction, None)

        interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        source.fetch_pending_tasks.assert_awaited_once_with(
            allowed_statuses=("На проверке", "Готово")
        )
        interaction.followup.send.assert_awaited_once()
        sent_text = interaction.followup.send.call_args.args[0]
        assert "Нечего публиковать" in sent_text
        assert "Google Sheets" in sent_text
        assert "На проверке" in sent_text
        assert "Готово" in sent_text
        assert interaction.followup.send.call_args.kwargs["ephemeral"] is True

    asyncio.run(_run())


def test_statuses_command_denies_user_without_role(tmp_path: Path) -> None:
    async def _run() -> None:
        notion = MagicMock()
        cfg = _make_config(tmp_path)
        bot = UpdateLoggerBot(cfg, notion, settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(1, [999]))
        await bot.handle_statuses_command(interaction, "Готово")

        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True
        assert bot.settings.get_statuses() == ("На проверке", "Готово")

    asyncio.run(_run())


def test_statuses_command_manual_update_and_unknown_warning(tmp_path: Path) -> None:
    async def _run() -> None:
        notion = MagicMock()
        notion.fetch_available_statuses = AsyncMock(return_value=["В работе", "Проверка", "Готово"])
        cfg = _make_config(tmp_path)
        bot = UpdateLoggerBot(cfg, notion, settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(1, [300]))
        await bot.handle_statuses_command(interaction, "На проверке, Готово")

        assert bot.settings.get_statuses() == ("На проверке", "Готово")
        sent_text = interaction.followup.send.call_args.args[0]
        assert "На проверке" in sent_text
        assert "Проверка" in sent_text  # Suggests real Notion status name

    asyncio.run(_run())


def test_statuses_command_interactive_select_saves_selection(tmp_path: Path) -> None:
    async def _run() -> None:
        notion = MagicMock()
        notion.fetch_available_statuses = AsyncMock(return_value=["В работе", "На проверке", "Готово"])
        cfg = _make_config(tmp_path)
        settings = SettingsStore(cfg.settings_path)
        bot = UpdateLoggerBot(cfg, notion, settings=settings)

        interaction = _make_interaction(_make_member(42, [300]))
        await bot.handle_statuses_command(interaction, None)

        view = interaction.followup.send.call_args.kwargs["view"]
        assert isinstance(view, StatusSelectView)
        assert [opt.label for opt in view.select.options] == ["В работе", "На проверке", "Готово"]
        assert [opt.label for opt in view.select.options if opt.default] == ["На проверке", "Готово"]

        # Simulate user selecting only "Готово"
        select_interaction = _make_interaction(_make_member(42, [300]))
        view.select._values = ["Готово"]
        await view.select.callback(select_interaction)

        assert settings.get_statuses() == ("Готово",)
        select_interaction.response.edit_message.assert_awaited_once()

    asyncio.run(_run())


def test_preview_publish_crossposts_and_marks_notion_and_blocks_double_click() -> None:
    async def _run() -> None:
        tasks = [
            NotionTask("p-1", "PYA-1", 1, "T1", "Фича", "New filament added."),
            NotionTask("p-2", "PYA-2", 2, "T2", "Баг", "Fixed crash."),
        ]
        batch = build_update_batch("Update 14.12", tasks)

        notion = MagicMock()
        notion.mark_tasks_released = AsyncMock(
            return_value=[(tasks[1], NotionAPIError("fail", status_code=500))]
        )
        bot = UpdateLoggerBot(_make_config(), notion)

        sent_message = MagicMock()
        sent_message.id = 777
        sent_message.jump_url = "https://discord.com/channels/100/200/777"
        sent_message.publish = AsyncMock()

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 200
        channel.is_news.return_value = True
        channel.send = AsyncMock(return_value=sent_message)
        bot.get_channel = MagicMock(return_value=channel)

        view = PreviewView(bot=bot, batch=batch, author_id=42)
        member = _make_member(42, [300])
        interaction1 = _make_interaction(member)
        interaction2 = _make_interaction(member)

        await view.publish_button.callback(interaction1)
        # Simulate second click immediately after
        await view.publish_button.callback(interaction2)

        # Channel send happened exactly once, without task IDs/footer
        channel.send.assert_awaited_once()
        public_embeds = channel.send.call_args.kwargs["embeds"]
        assert len(public_embeds) == 1
        assert public_embeds[0].footer.text is None
        assert "PYA-" not in (public_embeds[0].description or "")

        # Crosspost called on announcement channel
        sent_message.publish.assert_awaited_once()

        # Notion updated once with expected release label format
        notion.mark_tasks_released.assert_awaited_once()
        called_tasks, release_label = notion.mark_tasks_released.call_args.args
        assert called_tasks == batch.tasks
        assert release_label.startswith("Update 14.12 · ")

        # Ephemeral summary contains line count, message link, and failed ID
        interaction1.followup.send.assert_awaited_once()
        summary_text = interaction1.followup.send.call_args.args[0]
        assert "**2**" in summary_text
        assert sent_message.jump_url in summary_text
        assert "PYA-2" in summary_text
        assert interaction1.followup.send.call_args.kwargs["ephemeral"] is True

        # Second click was ignored safely
        interaction2.response.defer.assert_awaited_once()

    asyncio.run(_run())


def test_preview_publish_does_not_mark_notion_when_discord_send_fails() -> None:
    async def _run() -> None:
        tasks = [NotionTask("p-1", "PYA-1", 1, "T1", "Фича", "New filament added.")]
        batch = build_update_batch("Update 14.12", tasks)

        notion = MagicMock()
        notion.mark_tasks_released = AsyncMock()
        bot = UpdateLoggerBot(_make_config(), notion)

        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 200
        channel.send = AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
        )
        bot.get_channel = MagicMock(return_value=channel)

        view = PreviewView(bot=bot, batch=batch, author_id=42)
        interaction = _make_interaction(_make_member(42, [300]))

        await view.publish_button.callback(interaction)

        notion.mark_tasks_released.assert_not_awaited()
        interaction.followup.send.assert_awaited_once()
        assert interaction.followup.send.call_args.kwargs["ephemeral"] is True

    asyncio.run(_run())


def test_preview_cancel_does_not_publish_or_update_notion() -> None:
    async def _run() -> None:
        tasks = [NotionTask("p-1", "PYA-1", 1, "T1", "Фича", "New filament added.")]
        batch = build_update_batch("Update 14.12", tasks)

        notion = MagicMock()
        notion.mark_tasks_released = AsyncMock()
        bot = UpdateLoggerBot(_make_config(), notion)

        view = PreviewView(bot=bot, batch=batch, author_id=42)
        interaction = _make_interaction(_make_member(42, [300]))

        await view.cancel_button.callback(interaction)

        notion.mark_tasks_released.assert_not_awaited()
        interaction.response.edit_message.assert_awaited_once()
        assert all(child.disabled for child in view.children if isinstance(child, discord.ui.Button))

    asyncio.run(_run())


def test_preview_timeout_disables_buttons_and_does_not_update_notion() -> None:
    async def _run() -> None:
        tasks = [NotionTask("p-1", "PYA-1", 1, "T1", "Фича", "New filament added.")]
        batch = build_update_batch("Update 14.12", tasks)

        notion = MagicMock()
        notion.mark_tasks_released = AsyncMock()
        bot = UpdateLoggerBot(_make_config(), notion)

        view = PreviewView(bot=bot, batch=batch, author_id=42)
        preview_msg = MagicMock(spec=discord.WebhookMessage)
        preview_msg.edit = AsyncMock()
        view.preview_message = preview_msg

        await view.on_timeout()

        notion.mark_tasks_released.assert_not_awaited()
        preview_msg.edit.assert_awaited_once()
        assert all(child.disabled for child in view.children if isinstance(child, discord.ui.Button))

    asyncio.run(_run())


def test_poll_and_publish_news_posts_greeting_banner_crossposts_and_marks_notion(
    tmp_path: Path,
) -> None:
    async def _run() -> None:
        tasks = [
            NotionTask("p-1", "PYA-1", 1, "T1", "Фича", "New animal filament."),
            NotionTask("p-2", "PYA-2", 2, "T2", "Баг", "Fixed shop crash."),
        ]
        notion = MagicMock()
        notion.fetch_pending_tasks = AsyncMock(return_value=tasks)
        notion.mark_tasks_released = AsyncMock(return_value=[])

        cfg = _make_config(tmp_path, news_channel_ids=(500, 501))
        settings = SettingsStore(cfg.settings_path)
        settings.set_news_greeting("Привет, @everyone! Новое обновление:")
        settings.save_news_image(b"\x89PNG\r\n\x1a\nbanner", ".png")

        bot = UpdateLoggerBot(cfg, notion, settings=settings)

        sent_message_1 = MagicMock()
        sent_message_1.id = 888
        sent_message_1.publish = AsyncMock()
        sent_message_2 = MagicMock()
        sent_message_2.id = 889
        sent_message_2.publish = AsyncMock()

        news_channel_1 = MagicMock(spec=discord.TextChannel)
        news_channel_1.id = 500
        news_channel_1.is_news.return_value = True
        news_channel_1.send = AsyncMock(return_value=sent_message_1)

        news_channel_2 = MagicMock(spec=discord.TextChannel)
        news_channel_2.id = 501
        news_channel_2.is_news.return_value = False
        news_channel_2.send = AsyncMock(return_value=sent_message_2)

        channels = {500: news_channel_1, 501: news_channel_2}
        bot.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))

        published = await bot.poll_and_publish_news_once()

        assert published is True
        notion.fetch_pending_tasks.assert_awaited_once_with(
            allowed_statuses=("На проверке", "Готово")
        )
        news_channel_1.send.assert_awaited_once()
        news_channel_2.send.assert_awaited_once()
        send_kwargs = news_channel_1.send.call_args.kwargs
        assert send_kwargs["content"] == "Привет, @everyone! Новое обновление:"
        assert isinstance(send_kwargs["file"], discord.File)
        assert send_kwargs["file"].filename == "news_image.png"
        assert send_kwargs["embeds"][0].image.url == "attachment://news_image.png"
        assert send_kwargs["embeds"][0].footer.text is None
        assert send_kwargs["allowed_mentions"].everyone is True

        sent_message_1.publish.assert_awaited_once()
        sent_message_2.publish.assert_not_awaited()
        notion.mark_tasks_released.assert_awaited_once()

    asyncio.run(_run())


def test_poll_and_publish_skips_failed_release_pages_on_next_cycle(tmp_path: Path) -> None:
    async def _run() -> None:
        task = NotionTask("p-stuck", "PYA-9", 9, "T9", "Фича", "New printer.")
        notion = MagicMock()
        notion.fetch_pending_tasks = AsyncMock(return_value=[task])
        notion.mark_tasks_released = AsyncMock(
            return_value=[(task, NotionAPIError("fail", status_code=500))]
        )

        cfg = _make_config(tmp_path, news_channel_ids=(500,))
        bot = UpdateLoggerBot(cfg, notion, settings=SettingsStore(cfg.settings_path))

        sent_message = MagicMock()
        sent_message.id = 900
        news_channel = MagicMock(spec=discord.TextChannel)
        news_channel.id = 500
        news_channel.is_news.return_value = False
        news_channel.send = AsyncMock(return_value=sent_message)
        bot.get_channel = MagicMock(return_value=news_channel)

        # First poll publishes and records p-stuck as failed-to-mark
        assert await bot.poll_and_publish_news_once() is True
        assert news_channel.send.await_count == 1

        # Second poll must NOT re-post the same page
        assert await bot.poll_and_publish_news_once() is False
        assert news_channel.send.await_count == 1

    asyncio.run(_run())


def test_poll_and_publish_respects_disabled_flag(tmp_path: Path) -> None:
    async def _run() -> None:
        notion = MagicMock()
        notion.fetch_pending_tasks = AsyncMock()
        cfg = _make_config(tmp_path, news_channel_ids=(500,))
        settings = SettingsStore(cfg.settings_path)
        settings.set_news_enabled(False)
        bot = UpdateLoggerBot(cfg, notion, settings=settings)

        assert await bot.poll_and_publish_news_once() is False
        notion.fetch_pending_tasks.assert_not_awaited()

    asyncio.run(_run())


def test_news_config_command_saves_greeting_image_and_enabled(tmp_path: Path) -> None:
    async def _run() -> None:
        notion = MagicMock()
        cfg = _make_config(tmp_path, news_channel_ids=(500,))
        settings = SettingsStore(cfg.settings_path)
        bot = UpdateLoggerBot(cfg, notion, settings=settings)

        attachment = MagicMock(spec=discord.Attachment)
        attachment.filename = "banner.png"
        attachment.content_type = "image/png"
        attachment.size = 1024
        attachment.read = AsyncMock(return_value=b"\x89PNG\r\n\x1a\nbanner")

        interaction = _make_interaction(_make_member(1, [300]))
        await bot.handle_news_config_command(
            interaction,
            greeting="Всем привет! @everyone",
            image=attachment,
            enabled=True,
        )

        assert settings.get_news_settings().greeting == "Всем привет! @everyone"
        assert settings.get_news_image_path() is not None
        send_kwargs = interaction.followup.send.call_args.kwargs
        assert send_kwargs["ephemeral"] is True
        assert send_kwargs["embed"].image.url == "attachment://news_image.png"
        assert isinstance(send_kwargs["file"], discord.File)

    asyncio.run(_run())


def test_patch_note_command_denies_user_without_role(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        bot = UpdateLoggerBot(cfg, MagicMock(), settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(1, [999]))
        interaction.response.send_modal = AsyncMock()
        await bot.handle_patch_note_command(interaction)

        interaction.response.send_modal.assert_not_awaited()
        interaction.response.send_message.assert_awaited_once()
        assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True

    asyncio.run(_run())


def test_patch_note_command_opens_modal_with_default_title(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        bot = UpdateLoggerBot(cfg, MagicMock(), settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(1, [300]))
        interaction.response.send_modal = AsyncMock()
        await bot.handle_patch_note_command(interaction, target="update")

        interaction.response.send_modal.assert_awaited_once()
        modal = interaction.response.send_modal.call_args.args[0]
        assert isinstance(modal, ManualPatchModal)
        assert modal.target == "update"
        assert modal.title_input.default.startswith("Update ")
        assert len(modal.children) == 5  # title + 4 sections (Discord modal limit)

    asyncio.run(_run())


def test_patch_note_news_target_requires_news_channel(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path, news_channel_ids=())
        bot = UpdateLoggerBot(cfg, MagicMock(), settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(1, [300]))
        interaction.response.send_modal = AsyncMock()
        await bot.handle_patch_note_command(interaction, target="news")

        interaction.response.send_modal.assert_not_awaited()
        assert "NEWS_CHANNEL_ID" in interaction.response.send_message.call_args.args[0]

    asyncio.run(_run())


def test_manual_patch_submit_rejects_empty_form(tmp_path: Path) -> None:
    async def _run() -> None:
        cfg = _make_config(tmp_path)
        bot = UpdateLoggerBot(cfg, MagicMock(), settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(1, [300]))
        await bot.handle_manual_patch_submit(
            interaction,
            target="update",
            raw_title="",
            sections=[("Фича", "  "), ("Баг", "")],
        )

        sent_text = interaction.response.send_message.call_args.args[0]
        assert "пустой" in sent_text

    asyncio.run(_run())


def test_manual_patch_submit_shows_preview_without_touching_source(tmp_path: Path) -> None:
    async def _run() -> None:
        source = MagicMock()
        source.source_name = "Google Sheets"
        source.mark_tasks_released = AsyncMock()
        cfg = _make_config(tmp_path)
        bot = UpdateLoggerBot(cfg, source, settings=SettingsStore(cfg.settings_path))

        interaction = _make_interaction(_make_member(42, [300]))
        interaction.original_response = AsyncMock(return_value=MagicMock())
        await bot.handle_manual_patch_submit(
            interaction,
            target="update",
            raw_title="Hotfix 1.2",
            sections=[("Фича", "New pets\n- Shiny prints."), ("Баг", "Fixed shop crash.")],
        )

        kwargs = interaction.response.send_message.call_args.kwargs
        assert kwargs["ephemeral"] is True
        description = kwargs["embeds"][0].description
        assert description.startswith("# Hotfix 1.2")
        assert "### • New pets" in description
        assert "### • Shiny prints" in description
        assert "## 🐛 Bug Fixes" in description
        view = kwargs["view"]
        assert isinstance(view, PreviewView)
        assert view.mark_released is False
        source.mark_tasks_released.assert_not_awaited()

    asyncio.run(_run())


def test_manual_preview_publish_to_update_channel_does_not_mark_source() -> None:
    async def _run() -> None:
        batch = build_manual_batch("Hotfix", [("Баг", "Fixed crash")])
        source = MagicMock()
        source.source_name = "Google Sheets"
        source.mark_tasks_released = AsyncMock()
        bot = UpdateLoggerBot(_make_config(), source)

        sent_message = MagicMock()
        sent_message.id = 1
        sent_message.jump_url = "https://discord.com/channels/100/200/1"
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 200
        channel.is_news.return_value = False
        channel.send = AsyncMock(return_value=sent_message)
        bot.get_channel = MagicMock(return_value=channel)

        view = PreviewView(bot=bot, batch=batch, author_id=42, mark_released=False)
        interaction = _make_interaction(_make_member(42, [300]))
        await view.publish_button.callback(interaction)

        channel.send.assert_awaited_once()
        source.mark_tasks_released.assert_not_awaited()
        summary = interaction.followup.send.call_args.args[0]
        assert sent_message.jump_url in summary
        assert "Ручная запись" in summary

    asyncio.run(_run())


def test_manual_preview_publish_to_news_uses_greeting_and_banner(tmp_path: Path) -> None:
    async def _run() -> None:
        batch = build_manual_batch("Hotfix", [("Фича", "New pets")])
        source = MagicMock()
        source.source_name = "Google Sheets"
        source.mark_tasks_released = AsyncMock()
        cfg = _make_config(tmp_path, news_channel_ids=(500,))
        settings = SettingsStore(cfg.settings_path)
        settings.set_news_greeting("@everyone новый патч!")
        settings.save_news_image(b"\x89PNG\r\n\x1a\nbanner", ".png")
        bot = UpdateLoggerBot(cfg, source, settings=settings)

        sent_message = MagicMock()
        sent_message.id = 5
        sent_message.jump_url = "https://discord.com/channels/100/500/5"
        news_channel = MagicMock(spec=discord.TextChannel)
        news_channel.id = 500
        news_channel.is_news.return_value = False
        news_channel.send = AsyncMock(return_value=sent_message)
        bot.get_channel = MagicMock(return_value=news_channel)

        view = PreviewView(bot=bot, batch=batch, author_id=42, target="news", mark_released=False)
        interaction = _make_interaction(_make_member(42, [300]))
        await view.publish_button.callback(interaction)

        send_kwargs = news_channel.send.call_args.kwargs
        assert send_kwargs["content"] == "@everyone новый патч!"
        assert send_kwargs["embeds"][0].image.url == "attachment://news_image.png"
        source.mark_tasks_released.assert_not_awaited()
        assert sent_message.jump_url in interaction.followup.send.call_args.args[0]

    asyncio.run(_run())

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot.config import Config, LegacyConfig
from bot.discord_bot import BugReportModal, ManualPatchModal, PreviewView, StatusSelectView, UpdateLoggerBot
from bot.formatter import build_manual_batch, build_update_batch
from bot.models import Task
from bot.settings import GuildSettingsStore
from bot.sheets import GoogleSheetsAPIError, SheetInfo

GUILD = 100
OTHER_GUILD = 101
SA_EMAIL = "bot@proj.iam.gserviceaccount.com"


def _make_source(tasks: list[Task] | None = None) -> MagicMock:
    source = MagicMock()
    source.source_name = "Google Sheets"
    source.fetch_pending_tasks = AsyncMock(return_value=tasks or [])
    source.fetch_available_statuses = AsyncMock(return_value=[])
    source.mark_tasks_released = AsyncMock(return_value=[])
    source.inspect = AsyncMock()
    return source


def _make_bot(
    tmp_path: Path,
    *,
    source: MagicMock | None = None,
    legacy: LegacyConfig | None = None,
) -> tuple[UpdateLoggerBot, MagicMock, MagicMock]:
    config = Config(
        discord_token="test-token",
        google_service_account_json="{}",
        database_path=tmp_path / "data" / "bot.db",
        legacy=legacy,
    )
    store = GuildSettingsStore(config.database_path)
    source = source or _make_source()
    sources = MagicMock()
    sources.service_account_email = SA_EMAIL
    sources.client_for = MagicMock(return_value=source)
    sources.aclose = AsyncMock()
    bot = UpdateLoggerBot(config, store, sources)
    return bot, source, sources


def _configure(bot: UpdateLoggerBot, guild_id: int = GUILD, **overrides) -> None:
    values = {
        "spreadsheet_id": f"sheet-{guild_id}",
        "sheet_name": "Задачи",
        "update_channel_id": 200,
        "news_channel_id": 500,
    }
    values.update(overrides)
    bot.store.update(guild_id, **values)


def _make_member(user_id: int, role_ids: list[int], *, admin: bool = False) -> discord.Member:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.roles = [SimpleNamespace(id=rid) for rid in role_ids]
    member.guild_permissions = discord.Permissions(manage_guild=True) if admin else discord.Permissions.none()
    member.__str__ = lambda self: f"user#{user_id}"
    return member


def _make_interaction(member: discord.Member, *, guild_id: int | None = GUILD) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = member
    interaction.guild_id = guild_id
    interaction.response = MagicMock()
    interaction.response.is_done.return_value = False
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.response.edit_message = AsyncMock()
    interaction.followup = MagicMock()
    interaction.followup.send = AsyncMock(return_value=MagicMock(spec=discord.WebhookMessage))
    interaction.original_response = AsyncMock(return_value=MagicMock())
    return interaction


def _make_channel(channel_id: int, *, news: bool = False, sent_id: int = 777) -> tuple[MagicMock, MagicMock]:
    sent_message = MagicMock()
    sent_message.id = sent_id
    sent_message.jump_url = f"https://discord.com/channels/{GUILD}/{channel_id}/{sent_id}"
    sent_message.publish = AsyncMock()
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.is_news.return_value = news
    channel.send = AsyncMock(return_value=sent_message)
    return channel, sent_message


def _admin() -> discord.Member:
    return _make_member(1, [], admin=True)


# --- access control -----------------------------------------------------------------------------


def test_update_denies_user_without_permission_or_role(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot, manager_role_id=300)

        interaction = _make_interaction(_make_member(1, [999]))
        await bot.handle_update_command(interaction, None)

        assert interaction.response.send_message.call_args.args[0].startswith("У вас нет прав")
        source.fetch_pending_tasks.assert_not_awaited()

    asyncio.run(_run())


def test_update_allows_configured_role_and_server_managers(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot, manager_role_id=300)

        for member in (_make_member(1, [300]), _make_member(2, [], admin=True)):
            interaction = _make_interaction(member)
            await bot.handle_update_command(interaction, None)
            interaction.response.defer.assert_awaited_once_with(ephemeral=True, thinking=True)
        assert source.fetch_pending_tasks.await_count == 2

    asyncio.run(_run())


def test_role_of_one_guild_does_not_grant_access_in_another(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot, GUILD, manager_role_id=300)
        _configure(bot, OTHER_GUILD, manager_role_id=301)

        interaction = _make_interaction(_make_member(1, [300]), guild_id=OTHER_GUILD)
        await bot.handle_update_command(interaction, None)
        source.fetch_pending_tasks.assert_not_awaited()

    asyncio.run(_run())


def test_commands_outside_guild_are_rejected(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        interaction = _make_interaction(_admin(), guild_id=None)
        await bot.handle_update_command(interaction, None)
        assert "только на сервере" in interaction.response.send_message.call_args.args[0]

    asyncio.run(_run())


# --- /update ------------------------------------------------------------------------------------


def test_update_requires_sheet_and_channel(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)

        interaction = _make_interaction(_admin())
        await bot.handle_update_command(interaction, None)
        assert "/setup sheet" in interaction.response.send_message.call_args.args[0]

        bot.store.update(GUILD, spreadsheet_id="sheet")
        interaction = _make_interaction(_admin())
        await bot.handle_update_command(interaction, None)
        assert "/setup channels" in interaction.response.send_message.call_args.args[0]
        source.fetch_pending_tasks.assert_not_awaited()

    asyncio.run(_run())


def test_update_uses_guild_sheet_statuses_and_reports_empty(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, sources = _make_bot(tmp_path)
        _configure(bot)
        bot.store.set_statuses(GUILD, ["Готово"])

        interaction = _make_interaction(_admin())
        await bot.handle_update_command(interaction, None)

        sources.client_for.assert_called_with(f"sheet-{GUILD}", "Задачи")
        source.fetch_pending_tasks.assert_awaited_once_with(allowed_statuses=("Готово",))
        sent_text = interaction.followup.send.call_args.args[0]
        assert "Нечего публиковать" in sent_text and "Готово" in sent_text

    asyncio.run(_run())


def test_update_403_shows_service_account_email(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        source.fetch_pending_tasks.side_effect = GoogleSheetsAPIError("denied", status_code=403)

        interaction = _make_interaction(_admin())
        await bot.handle_update_command(interaction, None)
        assert SA_EMAIL in interaction.followup.send.call_args.args[0]

    asyncio.run(_run())


def test_preview_publish_crossposts_marks_sheet_and_blocks_double_click(tmp_path: Path) -> None:
    async def _run() -> None:
        tasks = [
            Task("p-1", "PYA-1", 1, "T1", "Фича", "New filament added."),
            Task("p-2", "PYA-2", 2, "T2", "Баг", "Fixed crash."),
        ]
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        source.mark_tasks_released.return_value = [(tasks[1], GoogleSheetsAPIError("fail", status_code=500))]
        channel, sent_message = _make_channel(200, news=True)
        bot.get_channel = MagicMock(return_value=channel)

        batch = build_update_batch("Update 14.12", tasks)
        view = PreviewView(bot=bot, batch=batch, author_id=42, guild_id=GUILD, source=source)
        interaction1 = _make_interaction(_make_member(42, [], admin=True))
        interaction2 = _make_interaction(_make_member(42, [], admin=True))
        await view.publish_button.callback(interaction1)
        await view.publish_button.callback(interaction2)

        channel.send.assert_awaited_once()
        public_embeds = channel.send.call_args.kwargs["embeds"]
        assert public_embeds[0].footer.text is None
        assert "PYA-" not in (public_embeds[0].description or "")
        sent_message.publish.assert_awaited_once()

        source.mark_tasks_released.assert_awaited_once()
        called_tasks, release_label = source.mark_tasks_released.call_args.args
        assert called_tasks == batch.tasks
        assert release_label.startswith("Update 14.12 · ")

        summary_text = interaction1.followup.send.call_args.args[0]
        assert "**2**" in summary_text and sent_message.jump_url in summary_text and "PYA-2" in summary_text
        interaction2.response.defer.assert_awaited_once()

    asyncio.run(_run())


def test_preview_publish_does_not_mark_sheet_when_discord_send_fails(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        channel, _ = _make_channel(200)
        channel.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "Missing Access")
        bot.get_channel = MagicMock(return_value=channel)

        batch = build_update_batch("Update", [Task("p-1", "PYA-1", 1, "T1", "Фича", "New.")])
        view = PreviewView(bot=bot, batch=batch, author_id=42, guild_id=GUILD, source=source)
        interaction = _make_interaction(_make_member(42, [], admin=True))
        await view.publish_button.callback(interaction)

        source.mark_tasks_released.assert_not_awaited()
        assert interaction.followup.send.call_args.kwargs["ephemeral"] is True

    asyncio.run(_run())


def test_preview_cancel_and_timeout_do_not_publish(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        batch = build_update_batch("Update", [Task("p-1", "PYA-1", 1, "T1", "Фича", "New.")])

        view = PreviewView(bot=bot, batch=batch, author_id=42, guild_id=GUILD, source=source)
        interaction = _make_interaction(_make_member(42, [], admin=True))
        await view.cancel_button.callback(interaction)
        interaction.response.edit_message.assert_awaited_once()

        view2 = PreviewView(bot=bot, batch=batch, author_id=42, guild_id=GUILD, source=source)
        view2.preview_message = MagicMock(spec=discord.WebhookMessage)
        view2.preview_message.edit = AsyncMock()
        await view2.on_timeout()
        view2.preview_message.edit.assert_awaited_once()

        source.mark_tasks_released.assert_not_awaited()
        for v in (view, view2):
            assert all(child.disabled for child in v.children if isinstance(child, discord.ui.Button))

    asyncio.run(_run())


# --- automatic news -----------------------------------------------------------------------------


def test_poll_guild_posts_greeting_banner_crossposts_and_marks(tmp_path: Path) -> None:
    async def _run() -> None:
        tasks = [
            Task("p-1", "PYA-1", 1, "T1", "Фича", "New animal filament."),
            Task("p-2", "PYA-2", 2, "T2", "Баг", "Fixed shop crash."),
        ]
        bot, source, _ = _make_bot(tmp_path, source=_make_source(tasks))
        _configure(bot)
        bot.store.set_greeting(GUILD, "Привет, @everyone!")
        bot.store.save_news_image(GUILD, b"\x89PNG\r\n\x1a\nbanner", ".png")
        channel, sent_message = _make_channel(500, news=True)
        bot.get_channel = MagicMock(return_value=channel)

        assert await bot.poll_guild_news_once(bot.store.get(GUILD)) is True

        send_kwargs = channel.send.call_args.kwargs
        assert send_kwargs["content"] == "Привет, @everyone!"
        assert send_kwargs["file"].filename == "news_image.png"
        assert send_kwargs["embeds"][0].image.url == "attachment://news_image.png"
        assert send_kwargs["allowed_mentions"].everyone is True
        sent_message.publish.assert_awaited_once()
        source.mark_tasks_released.assert_awaited_once()

    asyncio.run(_run())


def test_poll_skips_rows_whose_release_failed(tmp_path: Path) -> None:
    async def _run() -> None:
        task = Task("p-1", "PYA-1", 1, "T1", "Фича", "New.")
        bot, source, _ = _make_bot(tmp_path, source=_make_source([task]))
        _configure(bot)
        source.mark_tasks_released.return_value = [(task, GoogleSheetsAPIError("fail", status_code=500))]
        channel, _ = _make_channel(500)
        bot.get_channel = MagicMock(return_value=channel)

        assert await bot.poll_guild_news_once(bot.store.get(GUILD)) is True
        assert await bot.poll_guild_news_once(bot.store.get(GUILD)) is False
        assert channel.send.await_count == 1

    asyncio.run(_run())


def test_poll_pauses_guild_on_config_error(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        source.fetch_pending_tasks.side_effect = GoogleSheetsAPIError("denied", status_code=403)

        assert await bot.poll_guild_news_once(bot.store.get(GUILD)) is False
        assert await bot.poll_guild_news_once(bot.store.get(GUILD)) is False
        assert source.fetch_pending_tasks.await_count == 1  # second poll skipped while paused

    asyncio.run(_run())


def test_poll_respects_disabled_and_unconfigured_guilds(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot, news_enabled=False)
        _configure(bot, OTHER_GUILD, news_channel_id=None)
        bot.get_guild = MagicMock(return_value=object())

        assert await bot.poll_all_guilds_once() == 0
        source.fetch_pending_tasks.assert_not_awaited()

    asyncio.run(_run())


def test_poll_all_guilds_is_isolated_per_guild(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        good = _make_source([Task("p-1", "1", 1, "T", "Фича", "Good news")])
        broken = _make_source()
        broken.fetch_pending_tasks.side_effect = RuntimeError("boom")
        bot, _, sources = _make_bot(tmp_path)
        sources.client_for = MagicMock(side_effect=lambda sid, _name=None: broken if sid == "sheet-101" else good)
        _configure(bot, GUILD)
        _configure(bot, OTHER_GUILD)
        _configure(bot, 102)  # bot is no longer in this guild
        bot.get_guild = MagicMock(side_effect=lambda gid: object() if gid in (GUILD, OTHER_GUILD) else None)
        channel, _ = _make_channel(500)
        bot.get_channel = MagicMock(return_value=channel)
        monkeypatch.setattr("bot.discord_bot.asyncio.sleep", AsyncMock())

        assert await bot.poll_all_guilds_once() == 1
        channel.send.assert_awaited_once()
        assert {call.args[0] for call in sources.client_for.call_args_list} == {"sheet-100", "sheet-101"}

    asyncio.run(_run())


# --- /statuses, /news_config --------------------------------------------------------------------


def test_statuses_are_saved_per_guild(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        source.fetch_available_statuses.return_value = ["В работе", "Проверка", "Готово"]

        interaction = _make_interaction(_admin())
        await bot.handle_statuses_command(interaction, "На проверке, Готово")
        assert bot.store.get(GUILD).statuses == ("На проверке", "Готово")
        assert bot.store.get(OTHER_GUILD).statuses == ("На проверке", "Готово")  # defaults, untouched
        assert "Проверка" in interaction.followup.send.call_args.args[0]

        interaction = _make_interaction(_admin())
        await bot.handle_statuses_command(interaction, None)
        view = interaction.followup.send.call_args.kwargs["view"]
        assert isinstance(view, StatusSelectView)
        view.select._values = ["Проверка"]
        select_interaction = _make_interaction(_admin())
        await view.select.callback(select_interaction)
        assert bot.store.get(GUILD).statuses == ("Проверка",)

    asyncio.run(_run())


def test_news_config_saves_per_guild(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot)
        image = MagicMock(spec=discord.Attachment)
        image.filename = "banner.png"
        image.size = 10
        image.content_type = "image/png"
        image.read = AsyncMock(return_value=b"png-bytes")

        interaction = _make_interaction(_admin())
        await bot.handle_news_config_command(interaction, greeting="Hi\\n@everyone", image=image, enabled=False)

        settings = bot.store.get(GUILD)
        assert settings.greeting == "Hi\n@everyone"
        assert settings.news_enabled is False
        assert settings.image_path is not None and settings.image_path.read_bytes() == b"png-bytes"
        assert bot.store.get(OTHER_GUILD).greeting is None
        kwargs = interaction.followup.send.call_args.kwargs
        assert "обновлены" in kwargs["content"]
        assert isinstance(kwargs["file"], discord.File)

    asyncio.run(_run())


# --- /patch_note --------------------------------------------------------------------------------


def test_patch_note_opens_modal_and_checks_channel(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot, news_channel_id=None)

        interaction = _make_interaction(_admin())
        await bot.handle_patch_note_command(interaction, target="news")
        interaction.response.send_modal.assert_not_awaited()
        assert "Канал новостей" in interaction.response.send_message.call_args.args[0]

        interaction = _make_interaction(_admin())
        await bot.handle_patch_note_command(interaction, target="update")
        modal = interaction.response.send_modal.call_args.args[0]
        assert isinstance(modal, ManualPatchModal)
        assert modal.title_input.default.startswith("Update ")
        assert len(modal.children) == 5

    asyncio.run(_run())


def test_manual_patch_submit_preview_and_empty(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)

        interaction = _make_interaction(_admin())
        await bot.handle_manual_patch_submit(interaction, target="update", raw_title="", sections=[("Баг", " ")])
        assert "пустой" in interaction.response.send_message.call_args.args[0]

        interaction = _make_interaction(_make_member(42, [], admin=True))
        await bot.handle_manual_patch_submit(
            interaction,
            target="update",
            raw_title="Hotfix 1.2",
            sections=[("Фича", "New pets\n- Shiny prints."), ("Баг", "Fixed shop crash.")],
        )
        kwargs = interaction.response.send_message.call_args.kwargs
        description = kwargs["embeds"][0].description
        assert description.startswith("# Hotfix 1.2") and "### • Shiny prints" in description
        assert kwargs["view"].mark_released is False
        source.mark_tasks_released.assert_not_awaited()

    asyncio.run(_run())


def test_manual_publish_to_news_uses_guild_greeting(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        bot.store.set_greeting(GUILD, "@everyone новый патч!")
        channel, sent_message = _make_channel(500)
        bot.get_channel = MagicMock(return_value=channel)

        batch = build_manual_batch("Hotfix", [("Фича", "New pets")])
        view = PreviewView(bot=bot, batch=batch, author_id=42, guild_id=GUILD, target="news", mark_released=False)
        interaction = _make_interaction(_make_member(42, [], admin=True))
        await view.publish_button.callback(interaction)

        assert channel.send.call_args.kwargs["content"] == "@everyone новый патч!"
        source.mark_tasks_released.assert_not_awaited()
        summary = interaction.followup.send.call_args.args[0]
        assert sent_message.jump_url in summary and "Ручная запись" in summary

    asyncio.run(_run())


# --- /setup -------------------------------------------------------------------------------------


def test_setup_requires_manage_server_even_with_bot_role(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot, manager_role_id=300)

        interaction = _make_interaction(_make_member(1, [300]))
        await bot.handle_setup_sheet(
            interaction, link="https://docs.google.com/spreadsheets/d/abcdefghijklmnopqrstuvwxyz/edit"
        )
        assert interaction.response.send_message.call_args.args[0].startswith("У вас нет прав")

    asyncio.run(_run())


def test_setup_sheet_validates_and_saves_resolved_tab(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, sources = _make_bot(tmp_path)
        source.inspect.return_value = SheetInfo(sheet_title="Задачи", task_rows=22, statuses=("Бэклог", "Готово"))
        sheet_id = "1EK7CZA-1-im7zRWLP5KsjlhHl75LF3zpI7ALbddiSzQ"

        interaction = _make_interaction(_admin())
        await bot.handle_setup_sheet(
            interaction, link=f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit?gid=1"
        )

        sources.client_for.assert_called_with(sheet_id, None)
        settings = bot.store.get(GUILD)
        assert settings.spreadsheet_id == sheet_id and settings.sheet_name == "Задачи"
        text = interaction.followup.send.call_args.args[0]
        assert "**22**" in text
        assert "На проверке" in text  # default status missing in the sheet → warning
        assert "/setup channels" in text

    asyncio.run(_run())


def test_setup_sheet_failure_explains_sharing_and_keeps_old_sheet(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        _configure(bot)
        source.inspect.side_effect = GoogleSheetsAPIError("denied", status_code=403)

        interaction = _make_interaction(_admin())
        await bot.handle_setup_sheet(
            interaction, link="https://docs.google.com/spreadsheets/d/zzzzzzzzzzzzzzzzzzzzzzzz/edit"
        )
        assert SA_EMAIL in interaction.followup.send.call_args.args[0]
        assert bot.store.get(GUILD).spreadsheet_id == f"sheet-{GUILD}"

        interaction = _make_interaction(_admin())
        await bot.handle_setup_sheet(interaction, link="not a link")
        assert "ссылку" in interaction.response.send_message.call_args.args[0]

    asyncio.run(_run())


def _make_text_channel(channel_id: int, guild_id: int, perms: discord.Permissions) -> MagicMock:
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.mention = f"<#{channel_id}>"
    channel.guild = SimpleNamespace(id=guild_id, me=object())
    channel.permissions_for = MagicMock(return_value=perms)
    return channel


def test_setup_channels_saves_and_warns_about_missing_permissions(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        good = discord.Permissions(view_channel=True, send_messages=True, embed_links=True)
        update = _make_text_channel(201, GUILD, good)
        news = _make_text_channel(501, GUILD, discord.Permissions(view_channel=True))

        interaction = _make_interaction(_admin())
        await bot.handle_setup_channels(interaction, update_channel=update, news_channel=news)

        settings = bot.store.get(GUILD)
        assert (settings.update_channel_id, settings.news_channel_id) == (201, 501)
        text = interaction.response.send_message.call_args.args[0]
        assert "Отправлять сообщения" in text and text.count("не хватает прав") == 1
        assert "/setup sheet" in text

        interaction = _make_interaction(_admin())
        await bot.handle_setup_channels(interaction, disable_news=True)
        assert bot.store.get(GUILD).news_channel_id is None

        foreign = _make_text_channel(999, OTHER_GUILD, good)
        interaction = _make_interaction(_admin())
        await bot.handle_setup_channels(interaction, update_channel=foreign)
        assert bot.store.get(GUILD).update_channel_id == 201

    asyncio.run(_run())


def test_setup_role_and_timezone(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        role = MagicMock(spec=discord.Role)
        role.id = 300
        role.mention = "<@&300>"
        role.guild = SimpleNamespace(id=GUILD)

        await bot.handle_setup_role(_make_interaction(_admin()), role=role)
        assert bot.store.get(GUILD).manager_role_id == 300
        await bot.handle_setup_role(_make_interaction(_admin()), clear=True)
        assert bot.store.get(GUILD).manager_role_id is None

        await bot.handle_setup_timezone(_make_interaction(_admin()), "America/New_York")
        assert bot.store.get(GUILD).timezone_name == "America/New_York"
        interaction = _make_interaction(_admin())
        await bot.handle_setup_timezone(interaction, "Mars/Olympus")
        assert "Неизвестный часовой пояс" in interaction.response.send_message.call_args.args[0]

    asyncio.run(_run())


def test_setup_show_lists_checklist_and_email(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        bot.store.update(GUILD, update_channel_id=200)
        interaction = _make_interaction(_admin())
        await bot.handle_setup_show(interaction)
        text = interaction.response.send_message.call_args.args[0]
        assert "⬜ Google-таблица" in text and "✅ Канал апдейтов" in text and SA_EMAIL in text

    asyncio.run(_run())


def test_setup_group_is_admin_only_and_commands_are_global(tmp_path: Path) -> None:
    bot, _, _ = _make_bot(tmp_path)
    names = {command.name for command in bot.tree.get_commands()}
    assert names == {"update", "patch_note", "statuses", "news_config", "setup", "bug"}
    # /bug is for players: no default permission restriction
    assert bot.tree.get_command("bug").default_permissions is None
    setup = bot.tree.get_command("setup")
    assert isinstance(setup, discord.app_commands.Group)
    assert setup.default_permissions is not None and setup.default_permissions.manage_guild
    assert {sub.name for sub in setup.commands} == {"show", "sheet", "channels", "role", "timezone", "bugs"}


# --- lifecycle & migration ----------------------------------------------------------------------


def test_guild_remove_deletes_settings(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot)
        await bot.on_guild_remove(SimpleNamespace(id=GUILD, name="Test"))
        assert bot.store.exists(GUILD) is False

    asyncio.run(_run())


def test_legacy_single_server_settings_are_imported_once(tmp_path: Path) -> None:
    async def _run() -> None:
        legacy_dir = tmp_path / "legacy"
        legacy_dir.mkdir()
        (legacy_dir / "news_image.png").write_bytes(b"old-banner")
        (legacy_dir / "settings.json").write_text(
            '{"allowed_statuses": ["Готово"], "news": {"enabled": true, "greeting": "Hi", '
            '"image_filename": "news_image.png"}}',
            encoding="utf-8",
        )
        legacy = LegacyConfig(
            guild_ids=(GUILD,),
            update_channel_ids=(200,),
            news_channel_ids=(500,),
            allowed_role_ids=(300,),
            spreadsheet_id="sheet-legacy",
            sheet_name="Задачи",
            settings_path=legacy_dir / "settings.json",
        )
        bot, _, _ = _make_bot(tmp_path, legacy=legacy)

        await bot.migrate_legacy_config()
        settings = bot.store.get(GUILD)
        assert settings.spreadsheet_id == "sheet-legacy"
        assert settings.sheet_name == "Задачи"
        assert (settings.update_channel_id, settings.news_channel_id, settings.manager_role_id) == (200, 500, 300)
        assert settings.statuses == ("Готово",)
        assert settings.greeting == "Hi"
        assert settings.image_path is not None and settings.image_path.read_bytes() == b"old-banner"

        # Later changes made through /setup are not overwritten on the next start
        bot.store.update(GUILD, update_channel_id=201)
        await bot.migrate_legacy_config()
        assert bot.store.get(GUILD).update_channel_id == 201

    asyncio.run(_run())


# --- oversized auto-posts -----------------------------------------------------------------------


def test_poll_splits_batch_that_exceeds_one_message(tmp_path: Path) -> None:
    async def _run() -> None:
        tasks = [
            Task(f"p-{i}", f"PYA-{i}", i, f"T{i}", "Фича", f"Feature {i}: " + "x" * 400)
            for i in range(1, 31)
        ]
        bot, source, _ = _make_bot(tmp_path, source=_make_source(tasks))
        _configure(bot)
        channel, _ = _make_channel(500)
        bot.get_channel = MagicMock(return_value=channel)

        assert await bot.poll_guild_news_once(bot.store.get(GUILD)) is True

        assert channel.send.await_count >= 2
        released = [task for call in source.mark_tasks_released.await_args_list for task in call.args[0]]
        assert sorted(task.display_id for task in released) == sorted(task.display_id for task in tasks)
        labels = [call.args[1] for call in source.mark_tasks_released.await_args_list]
        assert labels[0].startswith("Update") and f"(1/{len(labels)})" in labels[0]

    asyncio.run(_run())


# --- /bug ---------------------------------------------------------------------------------------


def _bug_interaction(member: discord.Member, channel_id: int = 600) -> MagicMock:
    interaction = _make_interaction(member)
    interaction.channel_id = channel_id
    return interaction


def test_bug_is_off_until_enabled(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot)
        interaction = _bug_interaction(_make_member(5, []))
        await bot.handle_bug_command(interaction)
        assert "не включён" in interaction.response.send_message.call_args.args[0]
        interaction.response.send_modal.assert_not_awaited()

    asyncio.run(_run())


def test_bug_only_in_its_channel_and_open_to_any_member(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot, bug_channel_id=600, manager_role_id=300)
        player = _make_member(5, [])

        wrong = _bug_interaction(player, channel_id=601)
        await bot.handle_bug_command(wrong)
        assert "<#600>" in wrong.response.send_message.call_args.args[0]

        right = _bug_interaction(player)
        await bot.handle_bug_command(right)
        assert isinstance(right.response.send_modal.call_args.args[0], BugReportModal)

    asyncio.run(_run())


def test_bug_submit_appends_row_and_applies_cooldown(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        source.append_task = AsyncMock(return_value="102")
        _configure(bot, bug_channel_id=600, bug_status="Бэклог")
        player = _make_member(5, [])

        interaction = _bug_interaction(player)
        await bot.handle_bug_submit(interaction, title="  Пэт   пропал ", details="После ребирфа")

        kwargs = source.append_task.call_args.kwargs
        assert kwargs["title"] == "Пэт пропал"
        assert kwargs["details"] == "После ребирфа"
        assert kwargs["status"] == "Бэклог"
        assert kwargs["task_type"] == "Баг"
        assert "(5)" in kwargs["reporter"]
        assert "**102**" in interaction.followup.send.call_args.args[0]

        again = _bug_interaction(player)
        await bot.handle_bug_command(again)
        assert "через" in again.response.send_message.call_args.args[0]
        again.response.send_modal.assert_not_awaited()

        other_player = _bug_interaction(_make_member(6, []))
        await bot.handle_bug_command(other_player)
        other_player.response.send_modal.assert_awaited_once()

    asyncio.run(_run())


def test_bug_submit_failure_does_not_start_cooldown(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, source, _ = _make_bot(tmp_path)
        source.append_task = AsyncMock(side_effect=GoogleSheetsAPIError("down", status_code=503))
        _configure(bot, bug_channel_id=600)
        player = _make_member(5, [])

        interaction = _bug_interaction(player)
        await bot.handle_bug_submit(interaction, title="Crash", details="")
        assert interaction.followup.send.call_args.args[0].startswith("❌")

        retry = _bug_interaction(player)
        await bot.handle_bug_command(retry)
        retry.response.send_modal.assert_awaited_once()

    asyncio.run(_run())


def test_setup_bugs_enables_sets_status_and_disables(tmp_path: Path) -> None:
    async def _run() -> None:
        bot, _, _ = _make_bot(tmp_path)
        _configure(bot)
        channel = MagicMock(spec=discord.TextChannel)
        channel.id = 600
        channel.guild = SimpleNamespace(id=GUILD)
        channel.mention = "<#600>"

        player = _make_interaction(_make_member(5, []))
        await bot.handle_setup_bugs(player, channel=channel)
        assert bot.store.get(GUILD).bug_channel_id is None

        admin = _make_interaction(_admin())
        await bot.handle_setup_bugs(admin, channel=channel, status="Бэклог")
        settings = bot.store.get(GUILD)
        assert settings.bug_channel_id == 600 and settings.bug_status == "Бэклог"
        assert "/bug" in bot.setup_overview(settings)

        admin = _make_interaction(_admin())
        await bot.handle_setup_bugs(admin, disable=True)
        assert bot.store.get(GUILD).bug_channel_id is None

    asyncio.run(_run())

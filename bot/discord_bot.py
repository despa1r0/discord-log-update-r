from __future__ import annotations

import asyncio
import logging
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import discord
from discord import app_commands

from .config import Config
from .formatter import (
    EMBED_COLOR,
    MANUAL_SECTIONS,
    EmbedLimitError,
    build_embeds,
    build_manual_batch,
    build_update_batch,
    format_release_label,
    resolve_title,
    split_update_batches,
)
from .models import Task, UpdateBatch
from .settings import (
    ALLOWED_IMAGE_EXTENSIONS,
    GuildSettings,
    GuildSettingsStore,
    load_legacy_settings,
)
from .sheets import parse_spreadsheet_id
from .source import DataSourceError, TaskSource

logger = logging.getLogger(__name__)

PREVIEW_TIMEOUT_SECONDS = 600.0  # 10 minutes
STATUS_SELECT_TIMEOUT_SECONDS = 300.0  # 5 minutes
MANUAL_MODAL_TIMEOUT_SECONDS = 900.0  # 15 minutes
MAX_MANUAL_SECTION_CHARS = 4000  # Discord text input limit
MAX_DISCORD_SELECT_OPTIONS = 25
MAX_NEWS_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MiB
# A guild whose spreadsheet is unreachable (unshared, deleted, wrong columns) is not polled for a while
POLL_PAUSE_ON_CONFIG_ERROR_SECONDS = 15 * 60
CONFIG_ERROR_STATUS_CODES = frozenset({401, 403, 404})
CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
# /bug: one report per player per this many seconds, per server
BUG_COOLDOWN_SECONDS = 120.0
MAX_BUG_TITLE_CHARS = 100
MAX_BUG_DETAILS_CHARS = 1000
BUG_TASK_TYPE = "Баг"
NO_ACCESS_MESSAGE = "У вас нет прав для использования этой команды."
GUILD_ONLY_MESSAGE = "Эта команда работает только на сервере."

PublishTarget = Literal["update", "news"]


class SourceFactory(Protocol):
    """Creates a task source for a spreadsheet (see sheets.SheetsClientFactory)."""

    service_account_email: str

    def client_for(self, spreadsheet_id: str, sheet_name: str | None = None) -> TaskSource: ...

    async def aclose(self) -> None: ...


def _format_status_list(statuses: tuple[str, ...] | list[str]) -> str:
    return ", ".join(f"**{name}**" for name in statuses)


def _format_empty_tasks_message(statuses: tuple[str, ...], source_name: str = "Google Sheets") -> str:
    joined = ", ".join(statuses)
    return f'Нечего публиковать: в {source_name} нет задач с полем "Для игроков" (статусы: {joined})'


def _can_manage_server(user: discord.abc.User) -> bool:
    if not isinstance(user, discord.Member):
        return False
    perms = user.guild_permissions
    return bool(perms.administrator or perms.manage_guild)


def _can_use_bot(user: discord.abc.User, settings: GuildSettings) -> bool:
    """Server managers always have access; additionally the role chosen in /setup role."""
    if _can_manage_server(user):
        return True
    if not isinstance(user, discord.Member) or settings.manager_role_id is None:
        return False
    return any(role.id == settings.manager_role_id for role in user.roles)


def _format_user_role_ids(interaction: discord.Interaction) -> str:
    user = interaction.user
    if not isinstance(user, discord.Member):
        return "(not a Member)"
    return ", ".join(str(role.id) for role in user.roles) or "(none)"


def _missing_channel_permissions(
    channel: discord.abc.GuildChannel,
    *,
    needs_files: bool = False,
    needs_mentions: bool = False,
) -> list[str]:
    """Human-readable list of permissions the bot lacks in a channel (empty if all is fine)."""
    me = channel.guild.me
    if me is None:
        return []
    perms = channel.permissions_for(me)
    required = [
        ("view_channel", "Просматривать канал"),
        ("send_messages", "Отправлять сообщения"),
        ("embed_links", "Встраивать ссылки"),
    ]
    if needs_files:
        required.append(("attach_files", "Прикреплять файлы"))
    if needs_mentions:
        required.append(("mention_everyone", "Упоминать @everyone и все роли"))
    return [label for attr, label in required if not getattr(perms, attr)]


class PreviewView(discord.ui.View):
    """Ephemeral preview controls for confirming or cancelling an update log."""

    def __init__(
        self,
        *,
        bot: UpdateLoggerBot,
        batch: UpdateBatch,
        author_id: int,
        guild_id: int,
        source: TaskSource | None = None,
        target: PublishTarget = "update",
        mark_released: bool = True,
        timeout: float = PREVIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.batch = batch
        self.author_id = author_id
        self.guild_id = guild_id
        self.source = source
        self.target: PublishTarget = target
        # Manual patch notes are not linked to table rows, so nothing is marked as released
        self.mark_released = mark_released and source is not None and bool(batch.tasks)
        self.preview_message: discord.WebhookMessage | discord.InteractionMessage | None = None
        self._lock = asyncio.Lock()
        self._handled = False

    @property
    def _source_name(self) -> str:
        return self.source.source_name if self.source is not None else "Google Sheets"

    def _disable_buttons(self) -> None:
        for item in self.children:
            if isinstance(item, discord.ui.Button):
                item.disabled = True

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Только автор команды может управлять этим предпросмотром.",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="Опубликовать", style=discord.ButtonStyle.success)
    async def publish_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[PreviewView],
    ) -> None:
        async with self._lock:
            if self._handled:
                await interaction.response.defer()
                return
            self._handled = True
            self._disable_buttons()
            self.stop()

        logger.info(
            "User %s (%d) confirmed publishing %r in guild %d (target=%s, %d lines, %d tasks).",
            interaction.user,
            interaction.user.id,
            self.batch.title,
            self.guild_id,
            self.target,
            len(self.batch.lines),
            len(self.batch.tasks),
        )

        # Immediately disable buttons to prevent double-clicks
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException as exc:
            logger.warning("Could not disable preview buttons before publishing: %s", exc)
            if not interaction.response.is_done():
                await interaction.response.defer(ephemeral=True)

        settings = self.bot.store.get(self.guild_id)
        if self.target == "news":
            await self._publish_to_news_channel(interaction, settings)
        else:
            await self._publish_to_update_channel(interaction, settings)

    async def _publish_to_update_channel(
        self,
        interaction: discord.Interaction,
        settings: GuildSettings,
    ) -> None:
        channel_id = settings.update_channel_id
        if channel_id is None:
            await interaction.followup.send(
                "Канал апдейтов не настроен. Администратор может указать его: `/setup channels update:#канал`.",
                ephemeral=True,
            )
            return

        channel = await self.bot.resolve_messageable_channel(channel_id)
        if channel is None:
            await interaction.followup.send(
                f"Не удалось опубликовать: канал `{channel_id}` не найден или у бота нет к нему доступа.",
                ephemeral=True,
            )
            return

        # Public embeds strictly without task IDs or technical fields
        try:
            public_embeds = build_embeds(self.batch, include_preview_footer=False)
        except EmbedLimitError as exc:
            logger.error("Failed to build public embeds: %s", exc)
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        async with self.bot.guild_lock(self.guild_id):
            try:
                sent_message = await channel.send(embeds=public_embeds)
            except discord.Forbidden:
                logger.error("Missing Send Messages / Embed Links permission in channel %d.", channel_id)
                await interaction.followup.send(
                    "Не удалось опубликовать: у бота нет прав на отправку сообщений или embed в канал апдейтов.",
                    ephemeral=True,
                )
                return
            except discord.HTTPException as exc:
                logger.error("Discord HTTP error sending update to channel %d: %s", channel_id, exc)
                await interaction.followup.send(
                    f"Не удалось отправить сообщение в Discord (HTTP {exc.status}). "
                    f"Задачи в {self._source_name} не изменены.",
                    ephemeral=True,
                )
                return

            logger.info(
                "Published update %r to channel %d (message_id=%d, lines=%d).",
                self.batch.title,
                channel_id,
                sent_message.id,
                len(self.batch.lines),
            )
            crosspost_warning = await self.bot.crosspost_if_announcement(channel, sent_message)

            # Only after successful Discord send: mark tasks as released in the data source
            failures = await self._mark_released(settings)

        summary_parts = [
            f"Опубликовано строк: **{len(self.batch.lines)}**.",
            f"Ссылка на сообщение: {sent_message.jump_url}",
        ]
        if crosspost_warning:
            summary_parts.append(crosspost_warning)
        summary_parts.extend(self._release_summary(failures))
        await interaction.followup.send("\n".join(summary_parts), ephemeral=True)

    async def _publish_to_news_channel(
        self,
        interaction: discord.Interaction,
        settings: GuildSettings,
    ) -> None:
        if settings.news_channel_id is None:
            await interaction.followup.send(
                "Канал новостей не настроен. Администратор может указать его: `/setup channels news:#канал`.",
                ephemeral=True,
            )
            return

        async with self.bot.guild_lock(self.guild_id):
            try:
                sent_messages = await self.bot.publish_news_batch(settings, self.batch)
            except EmbedLimitError as exc:
                logger.error("Failed to build news embeds: %s", exc)
                await interaction.followup.send(str(exc), ephemeral=True)
                return

            if not sent_messages:
                await interaction.followup.send(
                    "Не удалось опубликовать в канал новостей. Проверьте права бота в канале.",
                    ephemeral=True,
                )
                return

            failures = await self._mark_released(settings)

        summary_parts = [
            f"Опубликовано строк в канал новостей: **{len(self.batch.lines)}**.",
            *(f"Ссылка на сообщение: {message.jump_url}" for message in sent_messages),
            *self._release_summary(failures),
        ]
        await interaction.followup.send("\n".join(summary_parts), ephemeral=True)

    async def _mark_released(
        self,
        settings: GuildSettings,
    ) -> list[tuple[Task, DataSourceError]]:
        if not self.mark_released or self.source is None:
            return []
        published_at = datetime.now(settings.timezone)
        release_label = format_release_label(self.batch.title, published_at)
        failures = await self.source.mark_tasks_released(self.batch.tasks, release_label)
        logger.info(
            "Guild %d: marked %d/%d task(s) with release label %r (failed=%d).",
            self.guild_id,
            len(self.batch.tasks) - len(failures),
            len(self.batch.tasks),
            release_label,
            len(failures),
        )
        return failures

    def _release_summary(self, failures: list[tuple[Task, DataSourceError]]) -> list[str]:
        if not self.mark_released:
            return [f"ℹ️ Ручная запись: {self._source_name} не изменялся."]
        if failures:
            failed_ids = ", ".join(task.display_id for task, _ in failures)
            return [f"⚠️ Не удалось обновить поле «Релиз» в {self._source_name} для задач: {failed_ids}"]
        return []

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self,
        interaction: discord.Interaction,
        _button: discord.ui.Button[PreviewView],
    ) -> None:
        async with self._lock:
            if self._handled:
                await interaction.response.defer()
                return
            self._handled = True
            self._disable_buttons()
            self.stop()

        logger.info("User %s (%d) cancelled preview %r.", interaction.user, interaction.user.id, self.batch.title)
        await interaction.response.edit_message(content="Публикация отменена.", view=self)

    async def on_timeout(self) -> None:
        async with self._lock:
            if self._handled:
                return
            self._handled = True
            self._disable_buttons()

        if self.preview_message is not None:
            try:
                await self.preview_message.edit(
                    content="Время предпросмотра истекло (10 минут). Публикация отменена.",
                    view=self,
                )
            except discord.HTTPException as exc:
                logger.debug("Could not edit expired preview message: %s", exc)


class StatusSelect(discord.ui.Select["StatusSelectView"]):
    """Multi-select dropdown for choosing statuses the bot takes tasks from."""

    def __init__(self, *, options: list[str], current_statuses: tuple[str, ...]) -> None:
        current_set = set(current_statuses)
        select_options = [
            discord.SelectOption(label=name[:100], value=name[:100], default=name in current_set)
            for name in options[:MAX_DISCORD_SELECT_OPTIONS]
        ]
        super().__init__(
            placeholder="Выберите один или несколько статусов...",
            min_values=1,
            max_values=len(select_options),
            options=select_options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        assert self.view is not None
        try:
            saved = self.view.store.set_statuses(self.view.guild_id, self.values)
        except (OSError, ValueError) as exc:
            logger.error("Failed to save statuses from select menu: %s", exc)
            await interaction.response.send_message(f"Не удалось сохранить статусы: {exc}", ephemeral=True)
            return

        saved_set = set(saved)
        for option in self.options:
            option.default = option.value in saved_set

        logger.info("Guild %d: statuses updated via select menu: %s", self.view.guild_id, ", ".join(saved))
        await interaction.response.edit_message(
            content=(
                f"✅ Статусы сохранены: {_format_status_list(saved)}.\n"
                "Можете изменить выбор ниже или закрыть это сообщение."
            ),
            view=self.view,
        )


class StatusSelectView(discord.ui.View):
    """Ephemeral view for configuring active statuses of one guild."""

    def __init__(
        self,
        *,
        store: GuildSettingsStore,
        guild_id: int,
        options: list[str],
        current_statuses: tuple[str, ...],
        author_id: int,
        timeout: float = STATUS_SELECT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.store = store
        self.guild_id = guild_id
        self.author_id = author_id
        self.message: discord.WebhookMessage | None = None
        self.select = StatusSelect(options=options, current_statuses=current_statuses)
        self.add_item(self.select)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "Только автор команды может менять эти настройки.",
                ephemeral=True,
            )
            return False
        return True

    async def on_timeout(self) -> None:
        self.select.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass


class ManualPatchModal(discord.ui.Modal):
    """Form for writing a patch note by hand (one bullet per line in each section)."""

    def __init__(
        self,
        *,
        bot: UpdateLoggerBot,
        target: PublishTarget,
        default_title: str,
        timeout: float = MANUAL_MODAL_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(title="Ручной патч-лог", timeout=timeout)
        self.bot = bot
        self.target: PublishTarget = target
        self.title_input: discord.ui.TextInput[ManualPatchModal] = discord.ui.TextInput(
            label="Заголовок",
            default=default_title,
            placeholder=default_title,
            required=False,
            max_length=256,
        )
        self.add_item(self.title_input)

        self.section_inputs: list[tuple[str | None, discord.ui.TextInput[ManualPatchModal]]] = []
        for task_type, label, placeholder in MANUAL_SECTIONS:
            text_input: discord.ui.TextInput[ManualPatchModal] = discord.ui.TextInput(
                label=label,
                placeholder=placeholder,
                style=discord.TextStyle.paragraph,
                required=False,
                max_length=MAX_MANUAL_SECTION_CHARS,
            )
            self.add_item(text_input)
            self.section_inputs.append((task_type, text_input))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.bot.handle_manual_patch_submit(
            interaction,
            target=self.target,
            raw_title=self.title_input.value,
            sections=[(task_type, text_input.value) for task_type, text_input in self.section_inputs],
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("Error while handling manual patch note form: %s", error)
        message = "Не удалось обработать патч-лог. Подробности в логах."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass


class BugReportModal(discord.ui.Modal):
    """Form a player fills in with /bug; the report becomes a new row in the server's task sheet."""

    def __init__(self, *, bot: UpdateLoggerBot, timeout: float = MANUAL_MODAL_TIMEOUT_SECONDS) -> None:
        super().__init__(title="Сообщить о баге", timeout=timeout)
        self.bot = bot
        self.title_input: discord.ui.TextInput[BugReportModal] = discord.ui.TextInput(
            label="Что случилось?",
            placeholder="Коротко: например, «Пэт пропал после ребирфа»",
            required=True,
            max_length=MAX_BUG_TITLE_CHARS,
        )
        self.details_input: discord.ui.TextInput[BugReportModal] = discord.ui.TextInput(
            label="Подробнее (необязательно)",
            placeholder="Как повторить, где в игре, телефон или ПК",
            style=discord.TextStyle.paragraph,
            required=False,
            max_length=MAX_BUG_DETAILS_CHARS,
        )
        self.add_item(self.title_input)
        self.add_item(self.details_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await self.bot.handle_bug_submit(
            interaction,
            title=self.title_input.value,
            details=self.details_input.value or "",
        )

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        logger.exception("Error while handling bug report form: %s", error)
        message = "Не удалось отправить репорт. Попробуйте позже."
        try:
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.HTTPException:
            pass


class UpdateLoggerBot(discord.Client):
    """Multi-server Discord bot that publishes update logs and automated news from Google Sheets."""

    def __init__(
        self,
        config: Config,
        store: GuildSettingsStore,
        sources: SourceFactory,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.config = config
        self.store = store
        self.sources = sources
        self._guild_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._skip_autopost: defaultdict[int, set[str]] = defaultdict(set)
        self._poll_paused_until: dict[int, float] = {}
        # (guild_id, user_id) -> monotonic time of the last accepted /bug report
        self._bug_last_report: dict[tuple[int, int], float] = {}
        self._news_poll_task: asyncio.Task[None] | None = None
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    # --- infrastructure -----------------------------------------------------------------------

    def guild_lock(self, guild_id: int) -> asyncio.Lock:
        return self._guild_locks[guild_id]

    def source_for(self, settings: GuildSettings) -> TaskSource | None:
        if not settings.spreadsheet_id:
            return None
        return self.sources.client_for(settings.spreadsheet_id, settings.sheet_name)

    @property
    def service_account_email(self) -> str:
        email = getattr(self.sources, "service_account_email", "")
        return email if isinstance(email, str) else ""

    def _share_hint(self) -> str:
        email = self.service_account_email
        if not email:
            return "Откройте доступ к таблице сервисному аккаунту бота с правами **Редактор**."
        return f"Откройте доступ к таблице для `{email}` с правами **Редактор** (кнопка «Поделиться»)."

    async def resolve_messageable_channel(self, channel_id: int) -> discord.abc.Messageable | None:
        channel: Any = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                logger.error("Could not fetch Discord channel %d: %s", channel_id, exc)
                return None
        if not isinstance(channel, discord.abc.Messageable):
            logger.error("Channel %d has non-messageable type %s.", channel_id, type(channel).__name__)
            return None
        return channel

    async def crosspost_if_announcement(
        self,
        channel: discord.abc.Messageable,
        message: discord.Message,
    ) -> str | None:
        """Publish a message to followers in announcement channels; return a warning on failure."""
        if not (isinstance(channel, discord.TextChannel) and channel.is_news()):
            return None
        try:
            await message.publish()
            logger.info("Crossposted message %d in announcement channel %d.", message.id, channel.id)
            return None
        except discord.Forbidden:
            logger.warning("Missing permission to crosspost message %d in channel %d.", message.id, channel.id)
            return "⚠️ Сообщение отправлено, но не удалось опубликовать его для подписчиков (нет прав на crosspost)."
        except discord.HTTPException as exc:
            logger.warning("Failed to crosspost message %d in channel %d: %s", message.id, channel.id, exc)
            return f"⚠️ Сообщение отправлено, но не удалось выполнить crosspost (Discord HTTP {exc.status})."

    async def _deny(self, interaction: discord.Interaction, command: str) -> None:
        logger.warning(
            "Access denied for /%s in guild %s: user %s (%d) roles [%s].",
            command,
            interaction.guild_id,
            interaction.user,
            interaction.user.id,
            _format_user_role_ids(interaction),
        )
        await interaction.response.send_message(NO_ACCESS_MESSAGE, ephemeral=True)

    async def _authorize(self, interaction: discord.Interaction, command: str) -> GuildSettings | None:
        """Return the guild's settings if the user may use bot commands here, else reply and return None."""
        if interaction.guild_id is None:
            await interaction.response.send_message(GUILD_ONLY_MESSAGE, ephemeral=True)
            return None
        settings = self.store.get(interaction.guild_id)
        if not _can_use_bot(interaction.user, settings):
            await self._deny(interaction, command)
            return None
        return settings

    async def _authorize_admin(self, interaction: discord.Interaction, command: str) -> GuildSettings | None:
        """Like _authorize, but only for members with Manage Server / Administrator."""
        if interaction.guild_id is None:
            await interaction.response.send_message(GUILD_ONLY_MESSAGE, ephemeral=True)
            return None
        if not _can_manage_server(interaction.user):
            await self._deny(interaction, command)
            return None
        return self.store.get(interaction.guild_id)

    # --- command registration -----------------------------------------------------------------

    def _register_commands(self) -> None:
        tree = self.tree

        @tree.command(name="update", description="Собрать и опубликовать апдейт-лог из таблицы")
        @app_commands.guild_only()
        @app_commands.describe(title="Заголовок апдейта (по умолчанию Update DD.MM)")
        async def update_command(interaction: discord.Interaction, title: str | None = None) -> None:
            await self.handle_update_command(interaction, title)

        @tree.command(
            name="patch_note",
            description="Вручную написать патч-лог (без таблицы) и опубликовать с предпросмотром",
        )
        @app_commands.guild_only()
        @app_commands.describe(target="Куда опубликовать (по умолчанию — канал апдейтов)")
        @app_commands.choices(
            target=[
                app_commands.Choice(name="Канал апдейтов", value="update"),
                app_commands.Choice(name="Канал новостей (с приветствием и баннером)", value="news"),
            ]
        )
        async def patch_note_command(
            interaction: discord.Interaction,
            target: app_commands.Choice[str] | None = None,
        ) -> None:
            await self.handle_patch_note_command(
                interaction,
                target="news" if target is not None and target.value == "news" else "update",
            )

        @tree.command(name="statuses", description="Настроить статусы, из которых бот берёт задачи")
        @app_commands.guild_only()
        @app_commands.describe(statuses="Необязательно: статусы через запятую (например: На проверке, Готово)")
        async def statuses_command(interaction: discord.Interaction, statuses: str | None = None) -> None:
            await self.handle_statuses_command(interaction, statuses)

        @tree.command(name="news_config", description="Настроить приветствие, фото-баннер и автопостинг новостей")
        @app_commands.guild_only()
        @app_commands.describe(
            greeting="Приветствие над embed (поддерживает @everyone и \\n; укажите '-' чтобы убрать)",
            image="Фото-баннер для embed (PNG, JPG, WEBP или GIF, до 8 МБ)",
            clear_image="Удалить сохранённое фото-баннер",
            enabled="Включить (True) или приостановить (False) автопубликацию новостей",
        )
        async def news_config_command(
            interaction: discord.Interaction,
            greeting: str | None = None,
            image: discord.Attachment | None = None,
            clear_image: bool | None = None,
            enabled: bool | None = None,
        ) -> None:
            await self.handle_news_config_command(
                interaction,
                greeting=greeting,
                image=image,
                clear_image=clear_image,
                enabled=enabled,
            )

        @tree.command(name="bug", description="Сообщить разработчикам о баге в игре")
        @app_commands.guild_only()
        async def bug_command(interaction: discord.Interaction) -> None:
            await self.handle_bug_command(interaction)

        setup = app_commands.Group(
            name="setup",
            description="Настройка бота на этом сервере (для администраторов)",
            guild_only=True,
            default_permissions=discord.Permissions(manage_guild=True),
        )

        @setup.command(name="show", description="Показать текущие настройки бота на сервере")
        async def setup_show(interaction: discord.Interaction) -> None:
            await self.handle_setup_show(interaction)

        @setup.command(name="sheet", description="Подключить Google-таблицу с задачами")
        @app_commands.describe(
            link="Ссылка на Google-таблицу",
            sheet_name="Название листа с задачами (необязательно — бот найдёт сам)",
        )
        async def setup_sheet(
            interaction: discord.Interaction,
            link: str,
            sheet_name: str | None = None,
        ) -> None:
            await self.handle_setup_sheet(interaction, link=link, sheet_name=sheet_name)

        @setup.command(name="channels", description="Выбрать каналы для апдейтов и автоновостей")
        @app_commands.describe(
            update="Канал для /update и /patch_note",
            news="Канал для автоматических новостей",
            disable_news="Отключить канал новостей (автопостинг перестанет работать)",
        )
        async def setup_channels(
            interaction: discord.Interaction,
            update: discord.TextChannel | None = None,
            news: discord.TextChannel | None = None,
            disable_news: bool | None = None,
        ) -> None:
            await self.handle_setup_channels(
                interaction,
                update_channel=update,
                news_channel=news,
                disable_news=bool(disable_news),
            )

        @setup.command(name="role", description="Роль, которой можно пользоваться ботом (кроме админов)")
        @app_commands.describe(
            role="Роль с доступом к /update, /patch_note, /statuses, /news_config",
            clear="Убрать роль",
        )
        async def setup_role(
            interaction: discord.Interaction,
            role: discord.Role | None = None,
            clear: bool | None = None,
        ) -> None:
            await self.handle_setup_role(interaction, role=role, clear=bool(clear))

        @setup.command(name="timezone", description="Часовой пояс для дат в заголовках и в «Релиз»")
        @app_commands.describe(timezone="IANA-таймзона, например Europe/Warsaw или America/New_York")
        async def setup_timezone(interaction: discord.Interaction, timezone: str) -> None:
            await self.handle_setup_timezone(interaction, timezone)

        @setup.command(name="bugs", description="Приём баг-репортов от игроков через /bug")
        @app_commands.describe(
            channel="Канал, в котором игроки могут писать /bug",
            status="Статус новых строк в таблице (по умолчанию «Новый»)",
            disable="Выключить приём баг-репортов",
        )
        async def setup_bugs(
            interaction: discord.Interaction,
            channel: discord.TextChannel | None = None,
            status: str | None = None,
            disable: bool | None = None,
        ) -> None:
            await self.handle_setup_bugs(interaction, channel=channel, status=status, disable=bool(disable))

        tree.add_command(setup)

        @tree.error
        async def on_app_command_error(
            interaction: discord.Interaction,
            error: app_commands.AppCommandError,
        ) -> None:
            logger.exception("Unhandled slash command error: %s", error)
            message = "Произошла непредвиденная ошибка при выполнении команды. Подробности в логах."
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True)
                else:
                    await interaction.response.send_message(message, ephemeral=True)
            except discord.HTTPException:
                logger.warning("Failed to send error response to user %s.", interaction.user)

    # --- lifecycle ----------------------------------------------------------------------------

    async def setup_hook(self) -> None:
        await self.migrate_legacy_config()
        await self._sync_commands()
        self._news_poll_task = asyncio.create_task(self._news_poll_loop(), name="news-poller")
        logger.info("Started news poller (interval=%ds).", self.config.news_poll_interval_seconds)

    async def _sync_commands(self) -> None:
        if self.config.dev_guild_ids:
            for guild_id in self.config.dev_guild_ids:
                guild = discord.Object(id=guild_id)
                self.tree.copy_global_to(guild=guild)
                try:
                    synced = await self.tree.sync(guild=guild)
                    logger.info("DEV: synced %d command(s) to guild %d.", len(synced), guild_id)
                except discord.HTTPException as exc:
                    logger.error("Failed to sync slash commands to dev guild %d: %s", guild_id, exc)
            return

        # The single-server version registered commands per guild; remove them to avoid duplicates
        legacy_guilds = self.config.legacy.guild_ids if self.config.legacy else ()
        for guild_id in legacy_guilds:
            guild = discord.Object(id=guild_id)
            self.tree.clear_commands(guild=guild)
            try:
                await self.tree.sync(guild=guild)
            except discord.HTTPException as exc:
                logger.warning("Could not clear old guild commands in %d: %s", guild_id, exc)

        try:
            synced = await self.tree.sync()
            logger.info(
                "Synced %d global slash command(s): %s",
                len(synced),
                ", ".join(f"/{command.name}" for command in synced),
            )
        except discord.HTTPException as exc:
            logger.error("Failed to sync global slash commands: %s", exc)

    async def on_ready(self) -> None:
        assert self.user is not None
        configured = self.store.list_all()
        logger.info(
            "Bot started as %s (id=%d) | guilds=%d | configured=%d | news-ready=%d | service_account=%s",
            self.user,
            self.user.id,
            len(self.guilds),
            len(configured),
            sum(1 for settings in configured if settings.news_ready),
            self.service_account_email or "unknown",
        )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        logger.info("Joined guild %s (%d, members=%s).", guild.name, guild.id, guild.member_count)
        channel = guild.system_channel
        if channel is None or not channel.permissions_for(guild.me).send_messages:
            return
        try:
            await channel.send(
                "👋 Спасибо, что добавили бота апдейт-логов!\n"
                "Администратору сервера: выполните `/setup sheet` (подключить Google-таблицу) "
                "и `/setup channels` (выбрать каналы). Текущие настройки — `/setup show`.",
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            logger.debug("Could not send welcome message in guild %d: %s", guild.id, exc)

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        logger.info("Removed from guild %s (%d); deleting its settings.", guild.name, guild.id)
        self.store.delete(guild.id)
        self._skip_autopost.pop(guild.id, None)
        self._poll_paused_until.pop(guild.id, None)
        self._guild_locks.pop(guild.id, None)
        for key in [key for key in self._bug_last_report if key[0] == guild.id]:
            del self._bug_last_report[key]

    async def close(self) -> None:
        logger.info("Shutting down bot.")
        if self._news_poll_task is not None and not self._news_poll_task.done():
            self._news_poll_task.cancel()
            try:
                await self._news_poll_task
            except asyncio.CancelledError:
                pass
        await self.sources.aclose()
        await super().close()

    # --- legacy migration ---------------------------------------------------------------------

    async def _channel_guild_id(self, channel_id: int) -> int | None:
        channel: Any = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return None
        guild = getattr(channel, "guild", None)
        return getattr(guild, "id", None)

    async def _pick_for_guild(self, guild_id: int, channel_ids: tuple[int, ...], single: bool) -> int | None:
        if not channel_ids:
            return None
        if single:
            return channel_ids[0]
        for channel_id in channel_ids:
            if await self._channel_guild_id(channel_id) == guild_id:
                return channel_id
        return None

    async def migrate_legacy_config(self) -> None:
        """Import settings of the single-server version (.env + settings.json) once per guild."""
        legacy = self.config.legacy
        if legacy is None:
            return
        legacy_settings = load_legacy_settings(legacy.settings_path)
        single = len(legacy.guild_ids) == 1

        for guild_id in legacy.guild_ids:
            if self.store.exists(guild_id):
                continue

            changes: dict[str, Any] = {}
            if legacy.spreadsheet_id:
                changes["spreadsheet_id"] = legacy.spreadsheet_id
                changes["sheet_name"] = legacy.sheet_name
            update_id = await self._pick_for_guild(guild_id, legacy.update_channel_ids, single)
            if update_id is not None:
                changes["update_channel_id"] = update_id
            news_id = await self._pick_for_guild(guild_id, legacy.news_channel_ids, single)
            if news_id is not None:
                changes["news_channel_id"] = news_id

            if legacy.allowed_role_ids:
                if single:
                    changes["manager_role_id"] = legacy.allowed_role_ids[0]
                else:
                    try:
                        guild = await self.fetch_guild(guild_id)
                        guild_role_ids = {role.id for role in guild.roles}
                        role_id = next((r for r in legacy.allowed_role_ids if r in guild_role_ids), None)
                        if role_id is not None:
                            changes["manager_role_id"] = role_id
                    except discord.HTTPException as exc:
                        logger.warning("Could not fetch roles of guild %d for migration: %s", guild_id, exc)

            if legacy_settings is not None:
                changes["statuses"] = legacy_settings.statuses
                changes["news_enabled"] = legacy_settings.news_enabled
                changes["greeting"] = legacy_settings.greeting

            self.store.update(guild_id, **changes)
            if legacy_settings is not None and legacy_settings.image_path is not None:
                try:
                    self.store.save_news_image(
                        guild_id,
                        legacy_settings.image_path.read_bytes(),
                        legacy_settings.image_path.suffix,
                    )
                except (OSError, ValueError) as exc:
                    logger.warning("Could not migrate news banner for guild %d: %s", guild_id, exc)

            logger.info(
                "Migrated legacy single-server settings into guild %d (%s).",
                guild_id,
                ", ".join(sorted(changes)) or "defaults",
            )

    # --- automatic news -----------------------------------------------------------------------

    async def _news_poll_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            started = time.monotonic()
            try:
                await self.poll_all_guilds_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error during automatic news poll.")
            elapsed = time.monotonic() - started
            await asyncio.sleep(max(1.0, self.config.news_poll_interval_seconds - elapsed))

    async def poll_all_guilds_once(self) -> int:
        """Poll every guild that has news configured; returns how many guilds published something."""
        guilds = [settings for settings in self.store.list_news_ready() if self.get_guild(settings.guild_id)]
        if not guilds:
            return 0
        # Spread requests over part of the interval to stay well within Google Sheets API quotas
        spacing = min(1.0, (self.config.news_poll_interval_seconds * 0.5) / len(guilds))
        published = 0
        for index, settings in enumerate(guilds):
            if index:
                await asyncio.sleep(spacing)
            try:
                if await self.poll_guild_news_once(settings):
                    published += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Guild %d: unexpected error during news poll.", settings.guild_id)
        return published

    async def poll_guild_news_once(self, settings: GuildSettings) -> bool:
        """Poll one guild's spreadsheet and publish matching tasks to its news channel."""
        guild_id = settings.guild_id
        if not settings.news_ready:
            return False
        paused_until = self._poll_paused_until.get(guild_id)
        if paused_until is not None and time.monotonic() < paused_until:
            return False

        source = self.source_for(settings)
        if source is None:
            return False

        async with self.guild_lock(guild_id):
            try:
                tasks = await source.fetch_pending_tasks(allowed_statuses=settings.statuses)
            except DataSourceError as exc:
                if exc.status_code in CONFIG_ERROR_STATUS_CODES or exc.code == "missing_columns":
                    self._poll_paused_until[guild_id] = time.monotonic() + POLL_PAUSE_ON_CONFIG_ERROR_SECONDS
                    logger.warning(
                        "Guild %d: spreadsheet is not usable (%s); pausing auto-news for %d min.",
                        guild_id,
                        exc,
                        POLL_PAUSE_ON_CONFIG_ERROR_SECONDS // 60,
                    )
                else:
                    logger.error("Guild %d: news poll failed: %s", guild_id, exc)
                return False
            self._poll_paused_until.pop(guild_id, None)

            skip = self._skip_autopost[guild_id]
            eligible_tasks = [task for task in tasks if task.page_id not in skip]
            if not eligible_tasks:
                return False

            image_path = settings.image_path
            batches, oversized = split_update_batches(
                resolve_title(None, datetime.now(settings.timezone)),
                eligible_tasks,
                image_url=f"attachment://{image_path.name}" if image_path is not None else None,
            )
            for task in oversized:
                skip.add(task.page_id)
            if oversized:
                logger.error(
                    "Guild %d: note of %s is too long for one Discord message; skipped until restart.",
                    guild_id,
                    ", ".join(task.display_id for task in oversized),
                )
            if not batches:
                return False

            published_any = False
            for batch in batches:
                try:
                    sent_messages = await self.publish_news_batch(settings, batch)
                except EmbedLimitError as exc:
                    logger.error("Guild %d: auto-post embeds exceed Discord limits: %s", guild_id, exc)
                    break

                if not sent_messages:
                    logger.error("Guild %d: auto-post failed; spreadsheet not updated.", guild_id)
                    break
                published_any = True

                release_label = format_release_label(batch.title, datetime.now(settings.timezone))
                failures = await source.mark_tasks_released(batch.tasks, release_label)
                if failures:
                    for failed_task, _ in failures:
                        skip.add(failed_task.page_id)
                    logger.error(
                        "Guild %d: published but failed to update 'Релиз' for %s; "
                        "skipping those rows until restart to prevent duplicates.",
                        guild_id,
                        ", ".join(task.display_id for task, _ in failures),
                    )
                else:
                    logger.info(
                        "Guild %d: auto-posted %d task(s) with release label %r.",
                        guild_id,
                        len(batch.tasks),
                        release_label,
                    )
            return published_any

    async def publish_news_batch(self, settings: GuildSettings, batch: UpdateBatch) -> list[discord.Message]:
        """Send a batch to the guild's news channel with its greeting and banner.

        Caller must hold the guild lock. Raises EmbedLimitError if the batch does not fit Discord limits.
        """
        if settings.news_channel_id is None:
            return []
        image_path = settings.image_path
        image_url = f"attachment://{image_path.name}" if image_path is not None else None
        public_embeds = build_embeds(batch, include_preview_footer=False, image_url=image_url)

        channel = await self.resolve_messageable_channel(settings.news_channel_id)
        if channel is None:
            return []

        send_kwargs: dict[str, Any] = {
            "embeds": public_embeds,
            "allowed_mentions": discord.AllowedMentions(everyone=True, roles=True, users=True),
        }
        if settings.greeting:
            send_kwargs["content"] = settings.greeting
        if image_path is not None:
            send_kwargs["file"] = discord.File(image_path, filename=image_path.name)

        try:
            sent_message = await channel.send(**send_kwargs)
        except discord.Forbidden:
            logger.error(
                "Missing permissions to send news in channel %d (Send Messages / Embed Links / Attach Files).",
                settings.news_channel_id,
            )
            return []
        except discord.HTTPException as exc:
            logger.error("Discord HTTP error posting news to channel %d: %s", settings.news_channel_id, exc)
            return []

        logger.info(
            "Guild %d: published news %r to channel %d (message_id=%d, lines=%d).",
            settings.guild_id,
            batch.title,
            settings.news_channel_id,
            sent_message.id,
            len(batch.lines),
        )
        await self.crosspost_if_announcement(channel, sent_message)
        return [sent_message]

    # --- /update ------------------------------------------------------------------------------

    async def handle_update_command(self, interaction: discord.Interaction, raw_title: str | None) -> None:
        settings = await self._authorize(interaction, "update")
        if settings is None:
            return

        source = self.source_for(settings)
        if source is None:
            await interaction.response.send_message(
                "Google-таблица ещё не подключена. Администратор может сделать это командой `/setup sheet`.",
                ephemeral=True,
            )
            return
        if settings.update_channel_id is None:
            await interaction.response.send_message(
                "Канал апдейтов не настроен. Администратор может указать его: `/setup channels update:#канал`.",
                ephemeral=True,
            )
            return

        try:
            resolved_title = resolve_title(raw_title, datetime.now(settings.timezone))
        except EmbedLimitError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            tasks = await source.fetch_pending_tasks(allowed_statuses=settings.statuses)
        except DataSourceError as exc:
            logger.error("Guild %d: /update query failed: %s", settings.guild_id, exc)
            hint = f"\n{self._share_hint()}" if exc.status_code == 403 else ""
            await interaction.followup.send(exc.user_message() + hint, ephemeral=True)
            return

        batch = build_update_batch(resolved_title, tasks)
        if not batch.lines:
            await interaction.followup.send(
                _format_empty_tasks_message(settings.statuses, source.source_name),
                ephemeral=True,
            )
            return

        try:
            preview_embeds = build_embeds(batch, include_preview_footer=True)
        except EmbedLimitError as exc:
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        view = PreviewView(
            bot=self,
            batch=batch,
            author_id=interaction.user.id,
            guild_id=settings.guild_id,
            source=source,
        )
        view.preview_message = await interaction.followup.send(
            embeds=preview_embeds,
            view=view,
            ephemeral=True,
            wait=True,
        )
        logger.info(
            "Guild %d: shown update preview %r to %s (%d lines, %d tasks).",
            settings.guild_id,
            batch.title,
            interaction.user,
            len(batch.lines),
            len(batch.tasks),
        )

    # --- /patch_note --------------------------------------------------------------------------

    async def handle_patch_note_command(
        self,
        interaction: discord.Interaction,
        *,
        target: PublishTarget = "update",
    ) -> None:
        settings = await self._authorize(interaction, "patch_note")
        if settings is None:
            return

        if target == "news" and settings.news_channel_id is None:
            await interaction.response.send_message(
                "⚠️ Канал новостей не настроен (`/setup channels news:#канал`).",
                ephemeral=True,
            )
            return
        if target == "update" and settings.update_channel_id is None:
            await interaction.response.send_message(
                "⚠️ Канал апдейтов не настроен (`/setup channels update:#канал`).",
                ephemeral=True,
            )
            return

        default_title = resolve_title(None, datetime.now(settings.timezone))
        await interaction.response.send_modal(
            ManualPatchModal(bot=self, target=target, default_title=default_title)
        )

    async def handle_manual_patch_submit(
        self,
        interaction: discord.Interaction,
        *,
        target: PublishTarget,
        raw_title: str | None,
        sections: list[tuple[str | None, str]],
    ) -> None:
        if interaction.guild_id is None:
            await interaction.response.send_message(GUILD_ONLY_MESSAGE, ephemeral=True)
            return
        settings = self.store.get(interaction.guild_id)

        try:
            title = resolve_title(raw_title, datetime.now(settings.timezone))
        except EmbedLimitError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        batch = build_manual_batch(title, sections)
        if not batch.lines:
            await interaction.response.send_message(
                "Патч-лог пустой: заполните хотя бы один раздел (каждая строка — отдельный пункт).",
                ephemeral=True,
            )
            return

        try:
            preview_embeds = build_embeds(batch, include_preview_footer=False)
        except EmbedLimitError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        if target == "news":
            extras = [
                name
                for name, present in (("приветствие", settings.greeting), ("фото-баннер", settings.image_path))
                if present
            ]
            where = "в канал новостей" + (f" (+ {', '.join(extras)})" if extras else "")
        else:
            where = "в канал апдейтов"

        view = PreviewView(
            bot=self,
            batch=batch,
            author_id=interaction.user.id,
            guild_id=settings.guild_id,
            source=None,
            target=target,
            mark_released=False,
        )
        await interaction.response.send_message(
            content=f"📝 Предпросмотр ручного патч-лога — будет опубликован {where}. Таблица не изменяется.",
            embeds=preview_embeds,
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            view.preview_message = await interaction.original_response()
        except discord.HTTPException as exc:
            logger.debug("Could not fetch manual preview message: %s", exc)

    # --- /statuses ----------------------------------------------------------------------------

    async def handle_statuses_command(self, interaction: discord.Interaction, raw_statuses: str | None) -> None:
        settings = await self._authorize(interaction, "statuses")
        if settings is None:
            return
        source = self.source_for(settings)

        await interaction.response.defer(ephemeral=True, thinking=True)

        if raw_statuses is not None and raw_statuses.strip():
            try:
                saved = self.store.set_statuses(settings.guild_id, raw_statuses.split(","))
            except ValueError:
                await interaction.followup.send(
                    "Укажите хотя бы один статус через запятую, например: `На проверке, Готово`.",
                    ephemeral=True,
                )
                return

            lines = [f"✅ Статусы обновлены: {_format_status_list(saved)}."]
            available: list[str] = []
            if source is not None:
                try:
                    available = await source.fetch_available_statuses()
                except DataSourceError as exc:
                    logger.warning("Guild %d: could not validate statuses: %s", settings.guild_id, exc)
            if available:
                available_fold = {name.casefold() for name in available}
                unknown = [name for name in saved if name.casefold() not in available_fold]
                if unknown:
                    lines.append(f"⚠️ В колонке «Статус» сейчас нет значений: {_format_status_list(unknown)}.")
                    lines.append(f"Доступные статусы: {_format_status_list(available)}.")
            await interaction.followup.send("\n".join(lines), ephemeral=True)
            return

        current = settings.statuses
        available_error: DataSourceError | None = None
        available = []
        if source is not None:
            try:
                available = await source.fetch_available_statuses()
            except DataSourceError as exc:
                logger.warning("Guild %d: could not fetch status options: %s", settings.guild_id, exc)
                available_error = exc

        if available and len(available) <= MAX_DISCORD_SELECT_OPTIONS:
            view = StatusSelectView(
                store=self.store,
                guild_id=settings.guild_id,
                options=available,
                current_statuses=current,
                author_id=interaction.user.id,
            )
            lines = [
                f"Текущие статусы: {_format_status_list(current)}.",
                "Выберите в меню ниже статусы, из которых бот должен брать задачи:",
            ]
            available_fold = {name.casefold() for name in available}
            missing_current = [name for name in current if name.casefold() not in available_fold]
            if missing_current:
                lines.append(
                    f"⚠️ Статусы {_format_status_list(missing_current)} не найдены в колонке «Статус» — "
                    "выберите актуальные варианты из списка."
                )
            view.message = await interaction.followup.send("\n".join(lines), view=view, ephemeral=True, wait=True)
            return

        fallback_lines = [f"Текущие статусы: {_format_status_list(current)}."]
        if source is None:
            fallback_lines.append("⚠️ Google-таблица не подключена (`/setup sheet`), список статусов недоступен.")
        elif available_error is not None:
            fallback_lines.append(f"⚠️ Не удалось загрузить список статусов: {available_error.user_message()}")
        elif len(available) > MAX_DISCORD_SELECT_OPTIONS:
            fallback_lines.append(f"В таблице более {MAX_DISCORD_SELECT_OPTIONS} статусов (лимит меню Discord).")
        fallback_lines.append("Чтобы изменить вручную, выполните: `/statuses statuses:На проверке, Готово`")
        await interaction.followup.send("\n".join(fallback_lines), ephemeral=True)

    # --- /news_config -------------------------------------------------------------------------

    async def handle_news_config_command(
        self,
        interaction: discord.Interaction,
        *,
        greeting: str | None = None,
        image: discord.Attachment | None = None,
        clear_image: bool | None = None,
        enabled: bool | None = None,
    ) -> None:
        settings = await self._authorize(interaction, "news_config")
        if settings is None:
            return
        guild_id = settings.guild_id

        await interaction.response.defer(ephemeral=True, thinking=True)
        changes: list[str] = []

        if greeting is not None:
            try:
                updated = self.store.set_greeting(guild_id, greeting)
            except (ValueError, OSError) as exc:
                await interaction.followup.send(f"Ошибка сохранения приветствия: {exc}", ephemeral=True)
                return
            changes.append("приветствие обновлено" if updated.greeting else "приветствие очищено")

        if clear_image:
            try:
                self.store.clear_news_image(guild_id)
            except OSError as exc:
                await interaction.followup.send(f"Ошибка удаления фото: {exc}", ephemeral=True)
                return
            changes.append("фото-баннер удалён")
        elif image is not None:
            if image.size > MAX_NEWS_IMAGE_BYTES:
                await interaction.followup.send(
                    f"Файл слишком большой ({image.size / (1024 * 1024):.1f} МБ, максимум 8 МБ).",
                    ephemeral=True,
                )
                return
            content_type = (image.content_type or "").split(";")[0].strip().lower()
            ext = CONTENT_TYPE_TO_EXT.get(content_type) or Path(image.filename).suffix.lower()
            if ext not in ALLOWED_IMAGE_EXTENSIONS:
                await interaction.followup.send(
                    "Неподдерживаемый формат файла. Прикрепите PNG, JPG, WEBP или GIF.",
                    ephemeral=True,
                )
                return
            try:
                self.store.save_news_image(guild_id, await image.read(), ext)
            except (discord.HTTPException, ValueError, OSError) as exc:
                logger.error("Guild %d: failed to save news image: %s", guild_id, exc)
                await interaction.followup.send(f"Не удалось сохранить изображение: {exc}", ephemeral=True)
                return
            changes.append(f"фото-баннер обновлён (`{image.filename}`)")

        if enabled is not None:
            self.store.set_news_enabled(guild_id, enabled)
            changes.append("автопостинг включён" if enabled else "автопостинг приостановлен")

        settings = self.store.get(guild_id)
        image_path = settings.image_path
        header = (
            f"✅ Настройки новостей обновлены ({', '.join(changes)})."
            if changes
            else "ℹ️ Текущие настройки автопубликации новостей:"
        )
        channel_line = (
            f"Канал новостей: <#{settings.news_channel_id}> "
            f"(проверка каждые {self.config.news_poll_interval_seconds} сек.)"
            if settings.news_channel_id
            else "⚠️ Канал новостей не настроен — `/setup channels news:#канал`."
        )
        sheet_line = "" if settings.has_sheet else "⚠️ Google-таблица не подключена — `/setup sheet`."
        greeting_line = (
            f"Приветствие над embed:\n> {settings.greeting.replace(chr(10), chr(10) + '> ')}"
            if settings.greeting
            else "Приветствие над embed: *не задано*"
        )
        content_text = "\n".join(
            line
            for line in [
                header,
                channel_line,
                sheet_line,
                f"Автопостинг: **{'включён' if settings.news_enabled else 'на паузе'}**",
                f"Активные статусы: {_format_status_list(settings.statuses)}",
                greeting_line,
                f"Фото-баннер: сохранён (`{image_path.name}`)" if image_path else "Фото-баннер: *не задан*",
            ]
            if line
        )

        preview_embed = discord.Embed(
            description=(
                f"# {resolve_title(None, datetime.now(settings.timezone))}\n\n"
                "## 🆕 New\n"
                "### • Drop chances are now shown for every filament\n"
                "### • Added new rare prints\n\n"
                "## 🐛 Bug Fixes\n"
                "### • Fixed crash on spawn"
            ),
            color=EMBED_COLOR,
        )
        send_kwargs: dict[str, Any] = {
            "content": content_text,
            "embed": preview_embed,
            "ephemeral": True,
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if image_path is not None:
            preview_embed.set_image(url=f"attachment://{image_path.name}")
            send_kwargs["file"] = discord.File(image_path, filename=image_path.name)
        await interaction.followup.send(**send_kwargs)

    # --- /setup -------------------------------------------------------------------------------

    def setup_overview(self, settings: GuildSettings) -> str:
        def channel(channel_id: int | None) -> str:
            return f"<#{channel_id}>" if channel_id else "*не задан*"

        sheet = (
            f"[таблица](https://docs.google.com/spreadsheets/d/{settings.spreadsheet_id}/edit)"
            f" — лист «{settings.sheet_name or 'авто'}»"
            if settings.spreadsheet_id
            else "*не подключена*"
        )
        checklist = [
            ("Google-таблица (`/setup sheet`)", settings.has_sheet),
            ("Канал апдейтов (`/setup channels update`)", settings.update_channel_id is not None),
            ("Канал новостей (`/setup channels news`) — для автопостинга", settings.news_channel_id is not None),
        ]
        role = f"<@&{settings.manager_role_id}>" if settings.manager_role_id else "*только админы*"
        lines = [
            "**Настройки бота на этом сервере**",
            f"Таблица: {sheet}",
            f"Канал апдейтов: {channel(settings.update_channel_id)}",
            f"Канал новостей: {channel(settings.news_channel_id)}",
            f"Роль с доступом: {role}",
            f"Часовой пояс: `{settings.timezone_name}`",
            f"Статусы: {_format_status_list(settings.statuses)}",
            f"Автопостинг: **{'включён' if settings.news_enabled else 'на паузе'}**",
            (
                f"Баг-репорты (/bug): {channel(settings.bug_channel_id)}, статус **{settings.bug_status}**"
                if settings.bug_channel_id is not None
                else "Баг-репорты (/bug): *выключены* (`/setup bugs`)"
            ),
            "",
            *(f"{'✅' if done else '⬜'} {label}" for label, done in checklist),
        ]
        if self.service_account_email:
            lines.append(f"\nEmail бота для доступа к таблице: `{self.service_account_email}`")
        return "\n".join(lines)

    async def handle_setup_show(self, interaction: discord.Interaction) -> None:
        settings = await self._authorize_admin(interaction, "setup show")
        if settings is None:
            return
        await interaction.response.send_message(
            self.setup_overview(settings),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
            suppress_embeds=True,
        )

    async def handle_setup_sheet(
        self,
        interaction: discord.Interaction,
        *,
        link: str,
        sheet_name: str | None = None,
    ) -> None:
        settings = await self._authorize_admin(interaction, "setup sheet")
        if settings is None:
            return
        try:
            spreadsheet_id = parse_spreadsheet_id(link)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        cleaned_sheet = sheet_name.strip() if sheet_name and sheet_name.strip() else None
        client = self.sources.client_for(spreadsheet_id, cleaned_sheet)
        try:
            info = await client.inspect()  # type: ignore[attr-defined]
        except DataSourceError as exc:
            logger.warning("Guild %d: /setup sheet check failed: %s", settings.guild_id, exc)
            await interaction.followup.send(
                f"❌ Не удалось подключить таблицу: {exc.user_message()}\n{self._share_hint()}",
                ephemeral=True,
            )
            return

        self.store.update(settings.guild_id, spreadsheet_id=spreadsheet_id, sheet_name=info.sheet_title)
        self._poll_paused_until.pop(settings.guild_id, None)
        self._skip_autopost.pop(settings.guild_id, None)
        logger.info(
            "Guild %d: connected spreadsheet %s (tab %r).",
            settings.guild_id,
            spreadsheet_id,
            info.sheet_title,
        )

        lines = [
            f"✅ Таблица подключена: лист «{info.sheet_title}».",
            f"Строк с задачами: **{info.task_rows}**.",
        ]
        if info.statuses:
            lines.append(f"Статусы в таблице: {_format_status_list(list(info.statuses))}.")
            available_fold = {name.casefold() for name in info.statuses}
            missing = [name for name in settings.statuses if name.casefold() not in available_fold]
            if missing:
                lines.append(
                    f"⚠️ Активных статусов {_format_status_list(missing)} нет в таблице — "
                    "настройте их через `/statuses`."
                )
        if settings.update_channel_id is None or settings.news_channel_id is None:
            lines.append("Следующий шаг: `/setup channels` — выбрать каналы для публикаций.")
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    async def handle_setup_channels(
        self,
        interaction: discord.Interaction,
        *,
        update_channel: discord.TextChannel | None = None,
        news_channel: discord.TextChannel | None = None,
        disable_news: bool = False,
    ) -> None:
        settings = await self._authorize_admin(interaction, "setup channels")
        if settings is None:
            return
        if update_channel is None and news_channel is None and not disable_news:
            await interaction.response.send_message(
                "Укажите хотя бы один канал: `update` и/или `news` (или `disable_news:True`).",
                ephemeral=True,
            )
            return

        for channel in (update_channel, news_channel):
            if channel is not None and channel.guild.id != settings.guild_id:
                await interaction.response.send_message("Канал должен быть на этом сервере.", ephemeral=True)
                return

        changes: dict[str, Any] = {}
        lines: list[str] = []
        if update_channel is not None:
            changes["update_channel_id"] = update_channel.id
            lines.append(f"✅ Канал апдейтов: {update_channel.mention}")
            missing = _missing_channel_permissions(update_channel)
            if missing:
                lines.append(f"⚠️ В {update_channel.mention} боту не хватает прав: {', '.join(missing)}.")
        if disable_news:
            changes["news_channel_id"] = None
            lines.append("✅ Канал новостей отключён — автопостинг не работает.")
        elif news_channel is not None:
            changes["news_channel_id"] = news_channel.id
            lines.append(f"✅ Канал новостей: {news_channel.mention}")
            missing = _missing_channel_permissions(
                news_channel,
                needs_files=settings.image_path is not None,
                needs_mentions=bool(settings.greeting and "@" in settings.greeting),
            )
            if missing:
                lines.append(f"⚠️ В {news_channel.mention} боту не хватает прав: {', '.join(missing)}.")

        self.store.update(settings.guild_id, **changes)
        logger.info("Guild %d: channels updated: %s", settings.guild_id, changes)
        if not settings.has_sheet:
            lines.append("Следующий шаг: `/setup sheet` — подключить Google-таблицу.")
        await interaction.response.send_message(
            "\n".join(lines),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_setup_role(
        self,
        interaction: discord.Interaction,
        *,
        role: discord.Role | None = None,
        clear: bool = False,
    ) -> None:
        settings = await self._authorize_admin(interaction, "setup role")
        if settings is None:
            return
        if clear:
            self.store.update(settings.guild_id, manager_role_id=None)
            message = "✅ Роль убрана: пользоваться ботом могут только участники с правом «Управлять сервером»."
        elif role is not None:
            if role.guild.id != settings.guild_id:
                await interaction.response.send_message("Роль должна быть с этого сервера.", ephemeral=True)
                return
            self.store.update(settings.guild_id, manager_role_id=role.id)
            message = (
                f"✅ Роль {role.mention} может пользоваться `/update`, `/patch_note`, `/statuses`, `/news_config`."
            )
        else:
            current = f"<@&{settings.manager_role_id}>" if settings.manager_role_id else "*не задана*"
            message = f"Текущая роль: {current}. Укажите `role` или `clear:True`."
        await interaction.response.send_message(
            message,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def handle_setup_timezone(self, interaction: discord.Interaction, timezone: str) -> None:
        settings = await self._authorize_admin(interaction, "setup timezone")
        if settings is None:
            return
        try:
            updated = self.store.update(settings.guild_id, timezone=timezone)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        now = datetime.now(updated.timezone).strftime("%d.%m %H:%M")
        await interaction.response.send_message(
            f"✅ Часовой пояс: `{updated.timezone_name}` (сейчас там {now}).",
            ephemeral=True,
        )

    # --- /bug ---------------------------------------------------------------------------------

    def _bug_cooldown_left(self, guild_id: int, user_id: int) -> float:
        last = self._bug_last_report.get((guild_id, user_id))
        if last is None:
            return 0.0
        return max(0.0, BUG_COOLDOWN_SECONDS - (time.monotonic() - last))

    async def handle_bug_command(self, interaction: discord.Interaction) -> None:
        """Open the bug report form for any member, in the server's bug channel only."""
        if interaction.guild_id is None:
            await interaction.response.send_message(GUILD_ONLY_MESSAGE, ephemeral=True)
            return
        settings = self.store.get(interaction.guild_id)
        if not settings.bugs_ready:
            await interaction.response.send_message(
                "Приём баг-репортов на этом сервере не включён.", ephemeral=True
            )
            return
        if interaction.channel_id != settings.bug_channel_id:
            await interaction.response.send_message(
                f"Баг-репорты принимаются в канале <#{settings.bug_channel_id}>.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return
        wait = self._bug_cooldown_left(settings.guild_id, interaction.user.id)
        if wait > 0:
            await interaction.response.send_message(
                f"Вы только что отправили репорт. Следующий можно через {int(wait) + 1} сек.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(BugReportModal(bot=self))

    async def handle_bug_submit(self, interaction: discord.Interaction, *, title: str, details: str) -> None:
        """Write a submitted bug report into the server's task sheet."""
        if interaction.guild_id is None:
            await interaction.response.send_message(GUILD_ONLY_MESSAGE, ephemeral=True)
            return
        settings = self.store.get(interaction.guild_id)
        source = self.source_for(settings)
        if not settings.bugs_ready or source is None:
            await interaction.response.send_message(
                "Приём баг-репортов на этом сервере не включён.", ephemeral=True
            )
            return
        cleaned_title = " ".join(title.split())
        if not cleaned_title:
            await interaction.response.send_message("Опишите баг хотя бы парой слов.", ephemeral=True)
            return
        key = (settings.guild_id, interaction.user.id)
        if self._bug_cooldown_left(*key) > 0:
            await interaction.response.send_message(
                "Вы только что отправили репорт. Попробуйте чуть позже.", ephemeral=True
            )
            return
        # Reserve the slot before the slow sheet write so a double submit cannot create two rows
        self._bug_last_report[key] = time.monotonic()

        await interaction.response.defer(ephemeral=True, thinking=True)
        now = datetime.now(settings.timezone)
        reporter = f"Discord /bug: {interaction.user} ({interaction.user.id}), {now.strftime('%d.%m.%Y %H:%M')}"
        try:
            async with self.guild_lock(settings.guild_id):
                task_id = await source.append_task(
                    title=cleaned_title,
                    details=details.strip(),
                    reporter=reporter,
                    status=settings.bug_status,
                    task_type=BUG_TASK_TYPE,
                    updated_at=now.strftime("%d.%m.%Y %H:%M"),
                )
        except DataSourceError as exc:
            self._bug_last_report.pop(key, None)
            logger.error("Guild %d: could not save /bug report: %s", settings.guild_id, exc)
            await interaction.followup.send(
                "❌ Не удалось сохранить репорт. Попробуйте позже — мы уже знаем о проблеме.",
                ephemeral=True,
            )
            return

        logger.info(
            "Guild %d: bug report %s saved from user %d.", settings.guild_id, task_id, interaction.user.id
        )
        await interaction.followup.send(
            f"✅ Спасибо! Репорт записан под номером **{task_id}**. Разработчики его посмотрят.",
            ephemeral=True,
        )

    async def handle_setup_bugs(
        self,
        interaction: discord.Interaction,
        *,
        channel: discord.TextChannel | None = None,
        status: str | None = None,
        disable: bool = False,
    ) -> None:
        settings = await self._authorize_admin(interaction, "setup bugs")
        if settings is None:
            return

        changes: dict[str, Any] = {}
        lines: list[str] = []
        if disable:
            changes["bug_channel_id"] = None
            lines.append("✅ Приём баг-репортов выключен.")
        elif channel is not None:
            if channel.guild.id != settings.guild_id:
                await interaction.response.send_message("Канал должен быть на этом сервере.", ephemeral=True)
                return
            changes["bug_channel_id"] = channel.id
            lines.append(f"✅ Игроки могут писать `/bug` в {channel.mention}.")
        if status is not None:
            changes["bug_status"] = status

        if not changes:
            current = (
                f"<#{settings.bug_channel_id}>" if settings.bug_channel_id is not None else "*выключены*"
            )
            await interaction.response.send_message(
                f"Баг-репорты: {current}, статус новых строк **{settings.bug_status}**.\n"
                "Укажите `channel`, `status` или `disable:True`.",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        try:
            updated = self.store.update(settings.guild_id, **changes)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return
        if status is not None:
            lines.append(f"✅ Новые репорты получают статус **{updated.bug_status}**.")
        if updated.bug_channel_id is not None and not updated.has_sheet:
            lines.append("⚠️ Таблица не подключена — сначала `/setup sheet`.")
        logger.info("Guild %d: bug report settings updated: %s", settings.guild_id, changes)
        await interaction.response.send_message(
            "\n".join(lines),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

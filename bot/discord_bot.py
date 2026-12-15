from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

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
)
from .models import UpdateBatch
from .settings import ALLOWED_IMAGE_EXTENSIONS, SettingsStore, normalize_statuses
from .source import DataSourceError, TaskSource

logger = logging.getLogger(__name__)

PREVIEW_TIMEOUT_SECONDS = 600.0  # 10 minutes
MANUAL_MODAL_TIMEOUT_SECONDS = 900.0  # 15 minutes
MAX_MANUAL_SECTION_CHARS = 4000  # Discord text input limit
STATUS_SELECT_TIMEOUT_SECONDS = 300.0  # 5 minutes
MAX_DISCORD_SELECT_OPTIONS = 25
MAX_NEWS_IMAGE_BYTES = 8 * 1024 * 1024  # 8 MiB
CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
}
EMPTY_TASKS_MESSAGE = 'Нечего публиковать: в Notion нет готовых задач с полем "Для игроков"'

PublishTarget = Literal["update", "news"]


def _format_status_list(statuses: tuple[str, ...] | list[str]) -> str:
    return ", ".join(f"**{name}**" for name in statuses)


def _format_empty_tasks_message(statuses: tuple[str, ...], source_name: str = "Google Sheets") -> str:
    if statuses == ("Готово",) and source_name == "Notion":
        return EMPTY_TASKS_MESSAGE
    joined = ", ".join(statuses)
    return f'Нечего публиковать: в {source_name} нет задач с полем "Для игроков" (статусы: {joined})'


def _has_allowed_role(interaction: discord.Interaction, allowed_role_ids: tuple[int, ...]) -> bool:
    user = interaction.user
    if not isinstance(user, discord.Member):
        return False
    allowed_set = set(allowed_role_ids)
    return any(role.id in allowed_set for role in user.roles)


def _format_user_role_ids(interaction: discord.Interaction) -> str:
    user = interaction.user
    if not isinstance(user, discord.Member):
        return "(not a Member)"
    return ", ".join(str(role.id) for role in user.roles) or "(none)"


class PreviewView(discord.ui.View):
    """Ephemeral preview controls for confirming or cancelling an update log."""

    def __init__(
        self,
        *,
        bot: UpdateLoggerBot,
        batch: UpdateBatch,
        author_id: int,
        target: PublishTarget = "update",
        mark_released: bool = True,
        timeout: float = PREVIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.batch = batch
        self.author_id = author_id
        self.target: PublishTarget = target
        # Manual patch notes are not linked to table rows, so nothing is marked as released
        self.mark_released = mark_released and bool(batch.tasks)
        self.preview_message: discord.WebhookMessage | None = None
        self._lock = asyncio.Lock()
        self._handled = False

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
            "User %s (%d) confirmed publishing update %r (%d lines, %d tasks).",
            interaction.user,
            interaction.user.id,
            self.batch.title,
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

        if self.target == "news":
            await self._publish_to_news_channels(interaction)
            return

        # Resolve target channel (matching current guild when multiple UPDATE_CHANNEL_IDs are configured)
        channel_id = await self.bot.resolve_update_channel_id(interaction.guild_id)
        channel: discord.abc.GuildChannel | discord.Thread | discord.abc.PrivateChannel | None = (
            self.bot.get_channel(channel_id)
        )
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(channel_id)
            except discord.NotFound:
                logger.error("Target UPDATE_CHANNEL_ID=%d was not found.", channel_id)
                await interaction.followup.send(
                    f"Не удалось опубликовать: канал `{channel_id}` не найден.",
                    ephemeral=True,
                )
                return
            except discord.Forbidden:
                logger.error("Missing access to target UPDATE_CHANNEL_ID=%d.", channel_id)
                await interaction.followup.send(
                    f"Не удалось опубликовать: у бота нет доступа к каналу `{channel_id}`.",
                    ephemeral=True,
                )
                return
            except discord.HTTPException as exc:
                logger.error("Discord error fetching channel %d: %s", channel_id, exc)
                await interaction.followup.send(
                    f"Не удалось получить целевой канал (Discord HTTP {exc.status}).",
                    ephemeral=True,
                )
                return

        if not isinstance(channel, discord.abc.Messageable):
            logger.error(
                "Target UPDATE_CHANNEL_ID=%d has non-messageable type %s.",
                channel_id,
                type(channel).__name__,
            )
            await interaction.followup.send(
                f"Не удалось опубликовать: канал `{channel_id}` не поддерживает отправку сообщений.",
                ephemeral=True,
            )
            return

        # Build public embeds (strictly without task IDs or technical fields)
        try:
            public_embeds = build_embeds(self.batch, include_preview_footer=False)
        except EmbedLimitError as exc:
            logger.error("Failed to build public embeds: %s", exc)
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        # Send message to target channel and mark Notion tasks under shared publish lock
        async with self.bot.publish_lock:
            try:
                sent_message = await channel.send(embeds=public_embeds)
            except discord.Forbidden:
                logger.error("Missing Send Messages / Embed Links permission in channel %d.", channel_id)
                await interaction.followup.send(
                    "Не удалось опубликовать: у бота нет прав на отправку сообщений или embed в целевой канал.",
                    ephemeral=True,
                )
                return
            except discord.HTTPException as exc:
                logger.error("Discord HTTP error sending update to channel %d: %s", channel_id, exc)
                await interaction.followup.send(
                    f"Не удалось отправить сообщение в Discord (HTTP {exc.status}). "
                    f"Задачи в {self.bot.source.source_name} не изменены.",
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

            # Crosspost if Announcement (News) channel
            crosspost_warning: str | None = None
            if isinstance(channel, discord.TextChannel) and channel.is_news():
                try:
                    await sent_message.publish()
                    logger.info(
                        "Crossposted update message %d in announcement channel %d.",
                        sent_message.id,
                        channel_id,
                    )
                except discord.Forbidden:
                    logger.warning(
                        "Missing permission to crosspost message %d in channel %d.",
                        sent_message.id,
                        channel_id,
                    )
                    crosspost_warning = (
                        "⚠️ Сообщение отправлено, но не удалось опубликовать его для подписчиков "
                        "(у бота нет прав на crosspost)."
                    )
                except discord.HTTPException as exc:
                    logger.warning(
                        "Failed to crosspost message %d in channel %d: %s",
                        sent_message.id,
                        channel_id,
                        exc,
                    )
                    crosspost_warning = (
                        f"⚠️ Сообщение отправлено, но не удалось выполнить crosspost (Discord HTTP {exc.status})."
                    )

            # Only after successful Discord send: mark tasks as released in the data source
            failures = await self._mark_released()

        # Build ephemeral summary
        summary_parts = [
            f"Опубликовано строк: **{len(self.batch.lines)}**.",
            f"Ссылка на сообщение: {sent_message.jump_url}",
        ]
        if crosspost_warning:
            summary_parts.append(crosspost_warning)
        summary_parts.extend(self._release_summary(failures))

        await interaction.followup.send("\n".join(summary_parts), ephemeral=True)

    async def _mark_released(self) -> list[tuple[Any, DataSourceError]]:
        if not self.mark_released:
            return []
        published_at = datetime.now(self.bot.config.timezone)
        release_label = format_release_label(self.batch.title, published_at)
        failures = await self.bot.source.mark_tasks_released(self.batch.tasks, release_label)
        logger.info(
            "Marked %d/%d %s task(s) with release label %r (failed=%d).",
            len(self.batch.tasks) - len(failures),
            len(self.batch.tasks),
            self.bot.source.source_name,
            release_label,
            len(failures),
        )
        return failures

    def _release_summary(self, failures: list[tuple[Any, DataSourceError]]) -> list[str]:
        if not self.mark_released:
            return [f"ℹ️ Ручная запись: {self.bot.source.source_name} не изменялся."]
        if failures:
            failed_ids = ", ".join(task.display_id for task, _ in failures)
            return [
                f"⚠️ Не удалось обновить поле «Релиз» в {self.bot.source.source_name} для задач: {failed_ids}"
            ]
        return []

    async def _publish_to_news_channels(self, interaction: discord.Interaction) -> None:
        async with self.bot.publish_lock:
            try:
                sent_messages = await self.bot.publish_news_batch(self.batch)
            except EmbedLimitError as exc:
                logger.error("Failed to build news embeds: %s", exc)
                await interaction.followup.send(str(exc), ephemeral=True)
                return

            if not sent_messages:
                await interaction.followup.send(
                    "Не удалось опубликовать ни в один канал новостей (NEWS_CHANNEL_ID). "
                    "Проверьте права бота, подробности в логах.",
                    ephemeral=True,
                )
                return

            failures = await self._mark_released()

        summary_parts = [
            f"Опубликовано строк: **{len(self.batch.lines)}** "
            f"в {len(sent_messages)}/{len(self.bot.config.news_channel_ids)} канал(ах) новостей.",
            *(f"Ссылка на сообщение: {message.jump_url}" for message in sent_messages),
            *self._release_summary(failures),
        ]
        await interaction.followup.send("\n".join(summary_parts), ephemeral=True)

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

        logger.info(
            "User %s (%d) cancelled update preview %r.",
            interaction.user,
            interaction.user.id,
            self.batch.title,
        )
        await interaction.response.edit_message(content="Публикация отменена.", view=self)

    async def on_timeout(self) -> None:
        async with self._lock:
            if self._handled:
                return
            self._handled = True
            self._disable_buttons()

        logger.info(
            "Update preview %r for user %d timed out after %.0fs.",
            self.batch.title,
            self.author_id,
            PREVIEW_TIMEOUT_SECONDS,
        )
        if self.preview_message is not None:
            try:
                await self.preview_message.edit(
                    content="Время предпросмотра истекло (10 минут). Публикация отменена.",
                    view=self,
                )
            except discord.HTTPException as exc:
                logger.debug("Could not edit expired preview message: %s", exc)


class StatusSelect(discord.ui.Select["StatusSelectView"]):
    """Multi-select dropdown for choosing Notion statuses included in /update."""

    def __init__(
        self,
        *,
        options: list[str],
        current_statuses: tuple[str, ...],
    ) -> None:
        current_set = set(current_statuses)
        select_options = [
            discord.SelectOption(
                label=name[:100],
                value=name[:100],
                default=name in current_set,
            )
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
            saved = self.view.settings.set_statuses(self.values)
        except (OSError, ValueError) as exc:
            logger.error("Failed to save statuses from select menu: %s", exc)
            await interaction.response.send_message(
                f"Не удалось сохранить настройки статусов: {exc}",
                ephemeral=True,
            )
            return

        saved_set = set(saved)
        for option in self.options:
            option.default = option.value in saved_set

        logger.info(
            "User %s (%d) updated statuses via /statuses select menu: %s",
            interaction.user,
            interaction.user.id,
            ", ".join(saved),
        )
        await interaction.response.edit_message(
            content=(
                f"✅ Статусы для `/update` сохранены: {_format_status_list(saved)}.\n"
                "Можете изменить выбор ниже или закрыть это сообщение."
            ),
            view=self.view,
        )


class StatusSelectView(discord.ui.View):
    """Ephemeral view for configuring active Notion statuses."""

    def __init__(
        self,
        *,
        settings: SettingsStore,
        options: list[str],
        current_statuses: tuple[str, ...],
        author_id: int,
        timeout: float = STATUS_SELECT_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.settings = settings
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


class UpdateLoggerBot(discord.Client):
    """Discord bot that publishes PRINT YOUR ANIMAL update logs and automated news."""

    def __init__(
        self,
        config: Config,
        source: TaskSource,
        settings: SettingsStore | None = None,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.config = config
        self.source = source
        self.settings = settings or SettingsStore(config.settings_path)
        self.publish_lock = asyncio.Lock()
        self._skip_autopost_page_ids: set[str] = set()
        self._news_poll_task: asyncio.Task[None] | None = None
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    def _register_commands(self) -> None:
        guilds = [discord.Object(id=gid) for gid in self.config.guild_ids]

        @self.tree.command(
            name="update",
            description="Собрать и опубликовать апдейт-лог из таблицы",
            guilds=guilds,
        )
        @app_commands.describe(
            title="Заголовок апдейта (по умолчанию Update DD.MM)",
        )
        async def update_command(
            interaction: discord.Interaction,
            title: str | None = None,
        ) -> None:
            await self.handle_update_command(interaction, title)

        @self.tree.command(
            name="patch_note",
            description="Вручную написать патч-лог (без таблицы) и опубликовать с предпросмотром",
            guilds=guilds,
        )
        @app_commands.describe(
            target="Куда опубликовать (по умолчанию — канал апдейтов)",
        )
        @app_commands.choices(
            target=[
                app_commands.Choice(name="Канал апдейтов (UPDATE_CHANNEL_ID)", value="update"),
                app_commands.Choice(
                    name="Канал новостей (NEWS_CHANNEL_ID, с приветствием и баннером)",
                    value="news",
                ),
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

        @self.tree.command(
            name="statuses",
            description="Настроить статусы, из которых бот берёт задачи",
            guilds=guilds,
        )
        @app_commands.describe(
            statuses="Необязательно: статусы через запятую (например: На проверке, Готово)",
        )
        async def statuses_command(
            interaction: discord.Interaction,
            statuses: str | None = None,
        ) -> None:
            await self.handle_statuses_command(interaction, statuses)

        @self.tree.command(
            name="news_config",
            description="Настроить приветствие, фото-баннер и автопостинг новостей",
            guilds=guilds,
        )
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

        @self.tree.error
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

    async def setup_hook(self) -> None:
        for guild_id in self.config.guild_ids:
            guild = discord.Object(id=guild_id)
            try:
                synced = await self.tree.sync(guild=guild)
                logger.info(
                    "Synced %d slash command(s) to guild %d: %s",
                    len(synced),
                    guild_id,
                    ", ".join(f"/{cmd.name}" for cmd in synced) or "(none)",
                )
            except discord.HTTPException as exc:
                logger.error("Failed to sync slash commands to guild %d: %s", guild_id, exc)

        if self.config.news_channel_ids:
            self._news_poll_task = asyncio.create_task(
                self._news_poll_loop(),
                name="news-poller",
            )
            logger.info(
                "Started automatic %s news poller for channel(s) %s (interval=%ds).",
                self.source.source_name,
                ", ".join(str(cid) for cid in self.config.news_channel_ids),
                self.config.news_poll_interval_seconds,
            )
        else:
            logger.info("NEWS_CHANNEL_ID is not set; automatic news publishing is disabled.")

    async def on_ready(self) -> None:
        assert self.user is not None
        logger.info(
            "Bot started as %s (id=%d) | source=%s | guilds=%s | update_channels=%s | news_channels=%s | timezone=%s | statuses=%s",
            self.user,
            self.user.id,
            self.source.source_name,
            ",".join(str(gid) for gid in self.config.guild_ids),
            ",".join(str(cid) for cid in self.config.update_channel_ids),
            ",".join(str(cid) for cid in self.config.news_channel_ids) or "disabled",
            self.config.timezone_name,
            ", ".join(self.settings.get_statuses()),
        )

    async def resolve_update_channel_id(self, guild_id: int | None) -> int:
        """Pick the UPDATE_CHANNEL_ID belonging to the current guild when multiple are configured."""
        if len(self.config.update_channel_ids) == 1 or guild_id is None:
            return self.config.update_channel_ids[0]

        for channel_id in self.config.update_channel_ids:
            channel = self.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue
            channel_guild = getattr(channel, "guild", None)
            if channel_guild is not None and getattr(channel_guild, "id", None) == guild_id:
                return channel_id

        return self.config.update_channel_ids[0]

    async def close(self) -> None:
        logger.info("Shutting down bot and closing %s HTTP client.", self.source.source_name)
        if self._news_poll_task is not None and not self._news_poll_task.done():
            self._news_poll_task.cancel()
            try:
                await self._news_poll_task
            except asyncio.CancelledError:
                pass
        await self.source.aclose()
        await super().close()

    async def _resolve_messageable_channel(
        self,
        channel_id: int,
    ) -> discord.abc.Messageable | None:
        channel: discord.abc.GuildChannel | discord.Thread | discord.abc.PrivateChannel | None = (
            self.get_channel(channel_id)
        )
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
                logger.error("Could not fetch Discord channel %d: %s", channel_id, exc)
                return None

        if not isinstance(channel, discord.abc.Messageable):
            logger.error(
                "Channel %d has non-messageable type %s.",
                channel_id,
                type(channel).__name__,
            )
            return None
        return channel

    async def _news_poll_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self.poll_and_publish_news_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Unexpected error during automatic %s news poll.", self.source.source_name)
            await asyncio.sleep(self.config.news_poll_interval_seconds)

    async def poll_and_publish_news_once(self) -> bool:
        """Poll the data source once and automatically publish matching tasks to all NEWS_CHANNEL_IDs."""
        channel_ids = self.config.news_channel_ids
        if not channel_ids:
            return False

        news_settings = self.settings.get_news_settings()
        if not news_settings.enabled:
            return False

        async with self.publish_lock:
            active_statuses = self.settings.get_statuses()
            try:
                tasks = await self.source.fetch_pending_tasks(allowed_statuses=active_statuses)
            except DataSourceError as exc:
                logger.error("Automatic news poll failed to query %s: %s", self.source.source_name, exc)
                return False

            eligible_tasks = [
                task for task in tasks if task.page_id not in self._skip_autopost_page_ids
            ]
            if not eligible_tasks:
                return False

            now = datetime.now(self.config.timezone)
            title = resolve_title(None, now)
            batch = build_update_batch(title, eligible_tasks)
            if not batch.lines:
                return False

            try:
                sent_messages = await self.publish_news_batch(batch)
            except EmbedLimitError as exc:
                logger.error("Auto-post embeds exceed Discord limits: %s", exc)
                return False
            published_channels = len(sent_messages)

            if published_channels == 0:
                logger.error(
                    "Auto-post failed for all configured NEWS_CHANNEL_IDs; %s not updated.",
                    self.source.source_name,
                )
                return False

            published_at = datetime.now(self.config.timezone)
            release_label = format_release_label(batch.title, published_at)
            failures = await self.source.mark_tasks_released(batch.tasks, release_label)
            if failures:
                failed_ids = []
                for failed_task, _ in failures:
                    self._skip_autopost_page_ids.add(failed_task.page_id)
                    failed_ids.append(failed_task.display_id)
                logger.error(
                    "Auto-post published to %d/%d channel(s) but failed to update %s 'Релиз' for: %s. "
                    "Skipping those rows until bot restart to prevent duplicate posts.",
                    published_channels,
                    len(channel_ids),
                    self.source.source_name,
                    ", ".join(failed_ids),
                )
            else:
                logger.info(
                    "Auto-post marked %d %s task(s) with release label %r (published to %d/%d channel(s)).",
                    len(batch.tasks),
                    self.source.source_name,
                    release_label,
                    published_channels,
                    len(channel_ids),
                )
            return True

    async def publish_news_batch(self, batch: UpdateBatch) -> list[discord.Message]:
        """Send a batch to every NEWS_CHANNEL_ID with the saved greeting and banner.

        Caller must hold publish_lock. Raises EmbedLimitError if the batch does not fit Discord limits.
        Returns the successfully sent messages (one per channel).
        """
        news_settings = self.settings.get_news_settings()
        image_path = self.settings.get_news_image_path()
        image_url = f"attachment://{image_path.name}" if image_path is not None else None
        public_embeds = build_embeds(batch, include_preview_footer=False, image_url=image_url)

        sent_messages: list[discord.Message] = []
        for channel_id in self.config.news_channel_ids:
            channel = await self._resolve_messageable_channel(channel_id)
            if channel is None:
                continue

            send_kwargs: dict[str, Any] = {
                "embeds": public_embeds,
                "allowed_mentions": discord.AllowedMentions(
                    everyone=True,
                    roles=True,
                    users=True,
                ),
            }
            if news_settings.greeting:
                send_kwargs["content"] = news_settings.greeting
            if image_path is not None:
                send_kwargs["file"] = discord.File(image_path, filename=image_path.name)

            try:
                sent_message = await channel.send(**send_kwargs)
            except discord.Forbidden:
                logger.error(
                    "Missing permissions to send news in channel %d "
                    "(check Send Messages / Embed Links / Attach Files).",
                    channel_id,
                )
                continue
            except discord.HTTPException as exc:
                logger.error("Discord HTTP error posting news to channel %d: %s", channel_id, exc)
                continue

            sent_messages.append(sent_message)
            logger.info(
                "Published news %r to channel %d (message_id=%d, lines=%d, tasks=%d, greeting=%s, image=%s).",
                batch.title,
                channel_id,
                sent_message.id,
                len(batch.lines),
                len(batch.tasks),
                bool(news_settings.greeting),
                image_path.name if image_path else "none",
            )

            if isinstance(channel, discord.TextChannel) and channel.is_news():
                try:
                    await sent_message.publish()
                    logger.info(
                        "Crossposted news message %d in announcement channel %d.",
                        sent_message.id,
                        channel_id,
                    )
                except (discord.Forbidden, discord.HTTPException) as exc:
                    logger.warning(
                        "Could not crosspost news message %d in channel %d: %s",
                        sent_message.id,
                        channel_id,
                        exc,
                    )

        return sent_messages

    async def handle_update_command(
        self,
        interaction: discord.Interaction,
        raw_title: str | None,
    ) -> None:
        logger.info(
            "/update invoked by %s (%d) with title=%r",
            interaction.user,
            interaction.user.id,
            raw_title,
        )

        if not _has_allowed_role(interaction, self.config.allowed_role_ids):
            logger.warning(
                "Access denied for /update: user %s (%d) has roles [%s], required one of [%s].",
                interaction.user,
                interaction.user.id,
                _format_user_role_ids(interaction),
                ", ".join(str(rid) for rid in self.config.allowed_role_ids),
            )
            await interaction.response.send_message(
                "У вас нет прав для использования этой команды.",
                ephemeral=True,
            )
            return

        now = datetime.now(self.config.timezone)
        try:
            resolved_title = resolve_title(raw_title, now)
        except EmbedLimitError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        active_statuses = self.settings.get_statuses()
        try:
            tasks = await self.source.fetch_pending_tasks(allowed_statuses=active_statuses)
        except DataSourceError as exc:
            logger.error("%s query failed during /update: %s", self.source.source_name, exc)
            await interaction.followup.send(exc.user_message(), ephemeral=True)
            return

        batch = build_update_batch(resolved_title, tasks)
        if not batch.lines:
            logger.info("/update found no publishable tasks (statuses=%s).", ", ".join(active_statuses))
            await interaction.followup.send(
                _format_empty_tasks_message(active_statuses, self.source.source_name),
                ephemeral=True,
            )
            return

        try:
            preview_embeds = build_embeds(batch, include_preview_footer=True)
        except EmbedLimitError as exc:
            logger.error("Preview embeds exceed Discord limits: %s", exc)
            await interaction.followup.send(str(exc), ephemeral=True)
            return

        view = PreviewView(
            bot=self,
            batch=batch,
            author_id=interaction.user.id,
        )
        preview_message = await interaction.followup.send(
            embeds=preview_embeds,
            view=view,
            ephemeral=True,
            wait=True,
        )
        view.preview_message = preview_message
        logger.info(
            "Shown update preview %r to %s (%d): %d line(s), %d task(s), %d embed(s).",
            batch.title,
            interaction.user,
            interaction.user.id,
            len(batch.lines),
            len(batch.tasks),
            len(preview_embeds),
        )

    async def handle_patch_note_command(
        self,
        interaction: discord.Interaction,
        *,
        target: PublishTarget = "update",
    ) -> None:
        logger.info(
            "/patch_note invoked by %s (%d) with target=%s",
            interaction.user,
            interaction.user.id,
            target,
        )

        if not _has_allowed_role(interaction, self.config.allowed_role_ids):
            logger.warning(
                "Access denied for /patch_note: user %s (%d) has roles [%s], required one of [%s].",
                interaction.user,
                interaction.user.id,
                _format_user_role_ids(interaction),
                ", ".join(str(rid) for rid in self.config.allowed_role_ids),
            )
            await interaction.response.send_message(
                "У вас нет прав для использования этой команды.",
                ephemeral=True,
            )
            return

        if target == "news" and not self.config.news_channel_ids:
            await interaction.response.send_message(
                "⚠️ `NEWS_CHANNEL_ID` не задан в `.env` — публиковать в канал новостей некуда.",
                ephemeral=True,
            )
            return

        default_title = resolve_title(None, datetime.now(self.config.timezone))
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
        try:
            title = resolve_title(raw_title, datetime.now(self.config.timezone))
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
            news_settings = self.settings.get_news_settings()
            image_path = self.settings.get_news_image_path()
            extras = []
            if news_settings.greeting:
                extras.append("приветствие")
            if image_path is not None:
                extras.append("фото-баннер")
            where = "в канал(ы) новостей" + (f" (+ {', '.join(extras)})" if extras else "")
        else:
            where = "в канал апдейтов"

        view = PreviewView(
            bot=self,
            batch=batch,
            author_id=interaction.user.id,
            target=target,
            mark_released=False,
        )
        await interaction.response.send_message(
            content=(
                f"📝 Предпросмотр ручного патч-лога — будет опубликован {where}. "
                f"{self.source.source_name} не изменяется."
            ),
            embeds=preview_embeds,
            view=view,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        try:
            view.preview_message = await interaction.original_response()
        except discord.HTTPException as exc:
            logger.debug("Could not fetch manual preview message: %s", exc)
        logger.info(
            "Shown manual patch preview %r to %s (%d): %d line(s), target=%s.",
            batch.title,
            interaction.user,
            interaction.user.id,
            len(batch.lines),
            target,
        )

    async def handle_statuses_command(
        self,
        interaction: discord.Interaction,
        raw_statuses: str | None,
    ) -> None:
        logger.info(
            "/statuses invoked by %s (%d) with statuses=%r",
            interaction.user,
            interaction.user.id,
            raw_statuses,
        )

        if not _has_allowed_role(interaction, self.config.allowed_role_ids):
            logger.warning(
                "Access denied for /statuses: user %s (%d) has roles [%s], required one of [%s].",
                interaction.user,
                interaction.user.id,
                _format_user_role_ids(interaction),
                ", ".join(str(rid) for rid in self.config.allowed_role_ids),
            )
            await interaction.response.send_message(
                "У вас нет прав для использования этой команды.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        # Manual comma-separated mode
        if raw_statuses is not None and raw_statuses.strip():
            parts = [part.strip() for part in raw_statuses.split(",")]
            try:
                parsed = normalize_statuses(parts)
            except ValueError:
                await interaction.followup.send(
                    "Укажите хотя бы один статус через запятую, например: `На проверке, Готово`.",
                    ephemeral=True,
                )
                return

            try:
                saved = self.settings.set_statuses(parsed)
            except OSError as exc:
                logger.error("Failed to persist statuses: %s", exc)
                await interaction.followup.send(
                    f"Не удалось сохранить настройки на диск: {exc}",
                    ephemeral=True,
                )
                return

            lines = [f"✅ Статусы для `/update` обновлены: {_format_status_list(saved)}."]
            try:
                available = await self.source.fetch_available_statuses()
            except DataSourceError as exc:
                logger.warning(
                    "Could not validate statuses against %s: %s",
                    self.source.source_name,
                    exc,
                )
                available = []

            if available:
                available_fold = {name.casefold() for name in available}
                unknown = [name for name in saved if name.casefold() not in available_fold]
                if unknown:
                    lines.append(
                        f"⚠️ В колонке «Статус» {self.source.source_name} сейчас нет значений: "
                        f"{_format_status_list(unknown)}."
                    )
                    lines.append(
                        f"Доступные статусы в {self.source.source_name}: {_format_status_list(available)}."
                    )

            await interaction.followup.send("\n".join(lines), ephemeral=True)
            return

        # Interactive select menu mode
        current = self.settings.get_statuses()
        available_error: DataSourceError | None = None
        try:
            available = await self.source.fetch_available_statuses()
        except DataSourceError as exc:
            logger.warning(
                "Could not fetch %s status options for /statuses: %s",
                self.source.source_name,
                exc,
            )
            available = []
            available_error = exc

        if available and len(available) <= MAX_DISCORD_SELECT_OPTIONS:
            view = StatusSelectView(
                settings=self.settings,
                options=available,
                current_statuses=current,
                author_id=interaction.user.id,
            )
            lines = [
                f"Текущие статусы ({self.source.source_name}): {_format_status_list(current)}.",
                "Выберите в меню ниже статусы, из которых бот должен брать задачи:",
            ]
            available_fold = {name.casefold() for name in available}
            missing_current = [name for name in current if name.casefold() not in available_fold]
            if missing_current:
                lines.append(
                    f"⚠️ Статусы {_format_status_list(missing_current)} не найдены в колонке «Статус» "
                    f"{self.source.source_name} — выберите актуальные варианты из списка."
                )
            msg = await interaction.followup.send(
                "\n".join(lines),
                view=view,
                ephemeral=True,
                wait=True,
            )
            view.message = msg
            return

        fallback_lines = [f"Текущие статусы ({self.source.source_name}): {_format_status_list(current)}."]
        if available_error is not None:
            fallback_lines.append(
                f"⚠️ Не удалось загрузить список статусов из {self.source.source_name}: "
                f"{available_error.user_message()}"
            )
        elif len(available) > MAX_DISCORD_SELECT_OPTIONS:
            fallback_lines.append(
                f"В {self.source.source_name} более {MAX_DISCORD_SELECT_OPTIONS} статусов (лимит меню Discord)."
            )
        fallback_lines.append(
            "Чтобы изменить вручную, выполните: `/statuses statuses:На проверке, Готово`"
        )
        await interaction.followup.send("\n".join(fallback_lines), ephemeral=True)

    async def handle_news_config_command(
        self,
        interaction: discord.Interaction,
        *,
        greeting: str | None = None,
        image: discord.Attachment | None = None,
        clear_image: bool | None = None,
        enabled: bool | None = None,
    ) -> None:
        logger.info(
            "/news_config invoked by %s (%d) (greeting=%s, image=%s, clear_image=%s, enabled=%s)",
            interaction.user,
            interaction.user.id,
            greeting is not None,
            image.filename if image is not None else None,
            clear_image,
            enabled,
        )

        if not _has_allowed_role(interaction, self.config.allowed_role_ids):
            logger.warning(
                "Access denied for /news_config: user %s (%d) has roles [%s], required one of [%s].",
                interaction.user,
                interaction.user.id,
                _format_user_role_ids(interaction),
                ", ".join(str(rid) for rid in self.config.allowed_role_ids),
            )
            await interaction.response.send_message(
                "У вас нет прав для использования этой команды.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        changes: list[str] = []

        if greeting is not None:
            try:
                updated = self.settings.set_news_greeting(greeting)
            except (ValueError, OSError) as exc:
                await interaction.followup.send(f"Ошибка сохранения приветствия: {exc}", ephemeral=True)
                return
            if updated.greeting:
                changes.append("приветствие обновлено")
            else:
                changes.append("приветствие очищено")

        if clear_image:
            try:
                self.settings.clear_news_image()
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
                image_bytes = await image.read()
                self.settings.save_news_image(image_bytes, ext)
            except (discord.HTTPException, ValueError, OSError) as exc:
                logger.error("Failed to download/save news image: %s", exc)
                await interaction.followup.send(
                    f"Не удалось сохранить изображение: {exc}",
                    ephemeral=True,
                )
                return
            changes.append(f"фото-баннер обновлён (`{image.filename}`)")

        if enabled is not None:
            try:
                self.settings.set_news_enabled(enabled)
            except OSError as exc:
                await interaction.followup.send(f"Ошибка сохранения настроек: {exc}", ephemeral=True)
                return
            changes.append("автопостинг включён" if enabled else "автопостинг приостановлен")

        news_settings = self.settings.get_news_settings()
        image_path = self.settings.get_news_image_path()
        active_statuses = self.settings.get_statuses()

        header = (
            f"✅ Настройки новостей обновлены ({', '.join(changes)})."
            if changes
            else "ℹ️ Текущие настройки автопубликации новостей:"
        )
        channels_formatted = ", ".join(f"<#{cid}>" for cid in self.config.news_channel_ids)
        channel_line = (
            f"Каналы новостей: {channels_formatted} (проверка каждые {self.config.news_poll_interval_seconds} сек.)"
            if self.config.news_channel_ids
            else "⚠️ `NEWS_CHANNEL_ID` не задан в `.env` — автопостинг отключён."
        )
        state_line = f"Автопостинг: **{'включён' if news_settings.enabled else 'на паузе'}**"
        source_line = f"Источник данных: **{self.source.source_name}**"
        statuses_line = f"Активные статусы: {_format_status_list(active_statuses)}"
        greeting_line = (
            f"Приветствие над embed:\n> {news_settings.greeting.replace(chr(10), chr(10) + '> ')}"
            if news_settings.greeting
            else "Приветствие над embed: *не задано*"
        )
        image_line = (
            f"Фото-баннер: сохранён (`{image_path.name}`)"
            if image_path is not None
            else "Фото-баннер: *не задан*"
        )

        content_text = "\n".join(
            [header, source_line, channel_line, state_line, statuses_line, greeting_line, image_line]
        )

        sample_title = resolve_title(None, datetime.now(self.config.timezone))
        preview_embed = discord.Embed(
            description=(
                f"# {sample_title}\n\n"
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

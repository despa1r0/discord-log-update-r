from __future__ import annotations

import asyncio
import logging
from datetime import datetime

import discord
from discord import app_commands

from .config import Config
from .formatter import (
    EmbedLimitError,
    build_embeds,
    build_update_batch,
    format_release_label,
    resolve_title,
)
from .models import UpdateBatch
from .notion import NotionAPIError, NotionClient

logger = logging.getLogger(__name__)

PREVIEW_TIMEOUT_SECONDS = 600.0  # 10 minutes
EMPTY_TASKS_MESSAGE = 'Нечего публиковать: в Notion нет готовых задач с полем "Для игроков"'


def _has_allowed_role(interaction: discord.Interaction, allowed_role_id: int) -> bool:
    user = interaction.user
    if not isinstance(user, discord.Member):
        return False
    return any(role.id == allowed_role_id for role in user.roles)


class PreviewView(discord.ui.View):
    """Ephemeral preview controls for confirming or cancelling an update log."""

    def __init__(
        self,
        *,
        bot: UpdateLoggerBot,
        batch: UpdateBatch,
        author_id: int,
        timeout: float = PREVIEW_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.batch = batch
        self.author_id = author_id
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

        # Resolve target channel
        channel_id = self.bot.config.update_channel_id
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

        # Send message to target channel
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
                f"Не удалось отправить сообщение в Discord (HTTP {exc.status}). Задачи в Notion не изменены.",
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

        # Only after successful Discord send: mark Notion tasks as released
        published_at = datetime.now(self.bot.config.timezone)
        release_label = format_release_label(self.batch.title, published_at)
        failures = await self.bot.notion.mark_tasks_released(self.batch.tasks, release_label)

        updated_count = len(self.batch.tasks) - len(failures)
        logger.info(
            "Marked %d/%d Notion task(s) with release label %r (failed=%d).",
            updated_count,
            len(self.batch.tasks),
            release_label,
            len(failures),
        )

        # Build ephemeral summary
        summary_parts = [
            f"Опубликовано строк: **{len(self.batch.lines)}**.",
            f"Ссылка на сообщение: {sent_message.jump_url}",
        ]
        if crosspost_warning:
            summary_parts.append(crosspost_warning)
        if failures:
            failed_ids = ", ".join(task.display_id for task, _ in failures)
            summary_parts.append(
                f"⚠️ Не удалось обновить поле «Релиз» в Notion для задач: {failed_ids}"
            )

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


class UpdateLoggerBot(discord.Client):
    """Discord bot that publishes PRINT YOUR ANIMAL update logs from Notion."""

    def __init__(self, config: Config, notion: NotionClient) -> None:
        intents = discord.Intents.default()
        super().__init__(intents=intents)
        self.config = config
        self.notion = notion
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    def _register_commands(self) -> None:
        guild = discord.Object(id=self.config.guild_id)

        @self.tree.command(
            name="update",
            description="Собрать и опубликовать апдейт-лог из Notion",
            guild=guild,
        )
        @app_commands.describe(
            title="Заголовок апдейта (по умолчанию Update DD.MM)",
        )
        async def update_command(
            interaction: discord.Interaction,
            title: str | None = None,
        ) -> None:
            await self.handle_update_command(interaction, title)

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
        guild = discord.Object(id=self.config.guild_id)
        synced = await self.tree.sync(guild=guild)
        logger.info(
            "Synced %d slash command(s) to guild %d: %s",
            len(synced),
            self.config.guild_id,
            ", ".join(f"/{cmd.name}" for cmd in synced) or "(none)",
        )

    async def on_ready(self) -> None:
        assert self.user is not None
        logger.info(
            "Bot started as %s (id=%d) | guild=%d | channel=%d | timezone=%s",
            self.user,
            self.user.id,
            self.config.guild_id,
            self.config.update_channel_id,
            self.config.timezone_name,
        )

    async def close(self) -> None:
        logger.info("Shutting down bot and closing Notion HTTP client.")
        await self.notion.aclose()
        await super().close()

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

        if not _has_allowed_role(interaction, self.config.allowed_role_id):
            logger.warning(
                "Access denied for /update: user %s (%d) lacks role %d.",
                interaction.user,
                interaction.user.id,
                self.config.allowed_role_id,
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

        try:
            tasks = await self.notion.fetch_pending_tasks()
        except NotionAPIError as exc:
            logger.error("Notion query failed during /update: %s", exc)
            await interaction.followup.send(exc.user_message(), ephemeral=True)
            return

        batch = build_update_batch(resolved_title, tasks)
        if not batch.lines:
            logger.info("/update found no publishable tasks.")
            await interaction.followup.send(EMPTY_TASKS_MESSAGE, ephemeral=True)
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

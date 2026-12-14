from __future__ import annotations

import logging
import sys

from .config import ConfigError, load_config
from .discord_bot import UpdateLoggerBot
from .notion import NotionClient
from .settings import SettingsStore


def configure_logging() -> None:
    """Configure stdout logging suitable for systemd / journalctl."""
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    root = logging.getLogger()
    root.handlers.clear()
    root.setLevel(logging.INFO)
    root.addHandler(handler)

    # Keep HTTP transport logs quiet so only meaningful application/error logs appear
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def main() -> None:
    configure_logging()
    logger = logging.getLogger(__name__)

    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        sys.exit(1)

    logger.info("Starting PRINT YOUR ANIMAL update log bot...")
    settings = SettingsStore(config.settings_path)
    notion = NotionClient(
        token=config.notion_token,
        data_source_id=config.notion_data_source_id,
    )
    bot = UpdateLoggerBot(config=config, notion=notion, settings=settings)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()

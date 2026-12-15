from __future__ import annotations

import logging
import sys

from .config import ConfigError, load_config
from .discord_bot import UpdateLoggerBot
from .settings import GuildSettingsStore
from .sheets import SheetsClientFactory
from .source import DataSourceError


def configure_logging() -> None:
    """Configure stdout logging suitable for Docker / systemd / journalctl."""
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

    try:
        sources = SheetsClientFactory.from_service_account(
            service_account_file=config.google_service_account_file,
            service_account_json=config.google_service_account_json,
        )
    except DataSourceError as exc:
        logger.error("Failed to load Google Service Account: %s", exc)
        sys.exit(1)

    store = GuildSettingsStore(config.database_path, default_timezone=config.default_timezone)
    logger.info(
        "Starting multi-server update log bot (database=%s, legacy_import=%s)...",
        config.database_path,
        "yes" if config.legacy else "no",
    )
    bot = UpdateLoggerBot(config=config, store=store, sources=sources)
    try:
        bot.run(config.discord_token, log_handler=None)
    finally:
        store.close()


if __name__ == "__main__":
    main()

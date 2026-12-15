from __future__ import annotations

import logging
import sys

from .config import Config, ConfigError, load_config
from .discord_bot import UpdateLoggerBot
from .notion import NotionClient
from .settings import SettingsStore
from .sheets import GoogleSheetsClient
from .source import DataSourceError, TaskSource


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


def build_task_source(config: Config) -> TaskSource:
    """Instantiate the active task data source (Google Sheets by default, or Notion)."""
    if config.data_source == "notion":
        assert config.notion_token is not None
        assert config.notion_data_source_id is not None
        return NotionClient(
            token=config.notion_token,
            data_source_id=config.notion_data_source_id,
        )

    assert config.google_spreadsheet_id is not None
    return GoogleSheetsClient(
        spreadsheet_id=config.google_spreadsheet_id,
        sheet_name=config.google_sheet_name,
        service_account_file=config.google_service_account_file,
        service_account_json=config.google_service_account_json,
    )


def main() -> None:
    configure_logging()
    logger = logging.getLogger(__name__)

    try:
        config = load_config()
    except ConfigError as exc:
        logger.error("Configuration error: %s", exc)
        sys.exit(1)

    logger.info(
        "Starting PRINT YOUR ANIMAL update log bot (data_source=%s)...",
        config.data_source,
    )
    settings = SettingsStore(config.settings_path)
    try:
        source = build_task_source(config)
    except DataSourceError as exc:
        logger.error("Failed to initialize %s client: %s", config.data_source, exc)
        sys.exit(1)

    bot = UpdateLoggerBot(config=config, source=source, settings=settings)
    bot.run(config.discord_token, log_handler=None)


if __name__ == "__main__":
    main()

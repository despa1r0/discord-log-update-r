from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import httpx

from .models import NotionTask
from .settings import DEFAULT_ALLOWED_STATUSES, normalize_statuses

logger = logging.getLogger(__name__)

NOTION_API_BASE_URL = "https://api.notion.com/v1"
NOTION_API_VERSION = "2025-09-03"

# Exact Russian property names in the Notion data source
PROP_TITLE = "Задача"
PROP_ID = "ID"
PROP_STATUS = "Статус"
PROP_TYPE = "Тип"
PROP_PLAYER_NOTE = "Для игроков"
PROP_RELEASE = "Релиз"

STATUS_DONE = "Готово"

RETRYABLE_STATUS_CODES = frozenset({409, 429, 500, 502, 503, 504})
MAX_NOTION_RICH_TEXT_CHUNK = 2000


class NotionAPIError(Exception):
    """Error raised when a Notion API request fails."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code

    def user_message(self) -> str:
        """Return a safe, concise Russian error description for Discord responses."""
        if self.status_code == 401:
            return "Ошибка авторизации Notion (401): проверьте NOTION_TOKEN."
        if self.status_code == 403:
            return "Нет доступа к Notion (403): проверьте права интеграции на базу."
        if self.status_code == 404:
            return (
                "Ресурс Notion не найден (404): проверьте NOTION_DATA_SOURCE_ID "
                "и доступ интеграции к базе."
            )
        if self.status_code == 429:
            return "Notion API ограничил частоту запросов (429). Попробуйте чуть позже."
        if self.status_code is not None and self.status_code >= 500:
            return f"Серверная ошибка Notion API ({self.status_code}). Попробуйте чуть позже."
        if self.status_code is not None:
            return f"Ошибка Notion API (HTTP {self.status_code}). Подробности в логах."
        return "Не удалось связаться с Notion API (сетевая ошибка или тайм-аут). Попробуйте позже."


def _extract_rich_text(prop: dict[str, Any] | None, field: str) -> str:
    if not prop:
        return ""
    items = prop.get(field)
    if not isinstance(items, list):
        return ""
    return "".join(str(item.get("plain_text", "")) for item in items if isinstance(item, dict))


def _parse_task(page: dict[str, Any]) -> NotionTask | None:
    if page.get("object") != "page":
        return None
    if page.get("archived") or page.get("in_trash"):
        return None

    page_id = str(page.get("id", "")).strip()
    if not page_id:
        return None

    properties = page.get("properties")
    if not isinstance(properties, dict):
        return None

    # ID (unique_id)
    id_prop = properties.get(PROP_ID)
    unique_id = id_prop.get("unique_id") if isinstance(id_prop, dict) else None
    prefix: str | None = None
    id_number: int | None = None
    if isinstance(unique_id, dict):
        raw_prefix = unique_id.get("prefix")
        if isinstance(raw_prefix, str) and raw_prefix.strip():
            prefix = raw_prefix.strip()
        raw_number = unique_id.get("number")
        if isinstance(raw_number, int):
            id_number = raw_number

    if id_number is not None:
        display_id = f"{prefix}-{id_number}" if prefix else str(id_number)
    else:
        display_id = page_id[:8]

    # Задача (title)
    title_prop = properties.get(PROP_TITLE)
    title = _extract_rich_text(title_prop if isinstance(title_prop, dict) else None, "title").strip()

    # Тип (select)
    type_prop = properties.get(PROP_TYPE)
    task_type: str | None = None
    if isinstance(type_prop, dict):
        select_obj = type_prop.get("select")
        if isinstance(select_obj, dict):
            raw_name = select_obj.get("name")
            if isinstance(raw_name, str) and raw_name.strip():
                task_type = raw_name.strip()

    # Для игроков (rich_text)
    note_prop = properties.get(PROP_PLAYER_NOTE)
    player_note = _extract_rich_text(
        note_prop if isinstance(note_prop, dict) else None,
        "rich_text",
    )

    return NotionTask(
        page_id=page_id,
        display_id=display_id,
        id_number=id_number,
        title=title,
        task_type=task_type,
        player_note=player_note,
    )


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    try:
        delay = float(header_value.strip())
    except ValueError:
        return None
    if delay < 0:
        return None
    return min(delay, 30.0)


def _extract_error_details(response: httpx.Response) -> tuple[str | None, str]:
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        return None, text[:300] if text else f"HTTP {response.status_code}"

    if isinstance(payload, dict):
        code = payload.get("code")
        message = payload.get("message")
        return (
            str(code) if code is not None else None,
            str(message) if message is not None else f"HTTP {response.status_code}",
        )
    return None, f"HTTP {response.status_code}"


class NotionClient:
    """Async Notion API client using the 2025-09-03 data_sources API."""

    def __init__(
        self,
        token: str,
        data_source_id: str,
        *,
        api_version: str = NOTION_API_VERSION,
        timeout: float = 20.0,
        max_retries: int = 3,
        base_backoff: float = 1.0,
        http_client: httpx.AsyncClient | None = None,
        sleep_func: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._data_source_id = data_source_id
        self._max_retries = max_retries
        self._base_backoff = base_backoff
        self._sleep = sleep_func
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=NOTION_API_BASE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "Notion-Version": api_version,
                "Content-Type": "application/json",
            },
            timeout=httpx.Timeout(timeout),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        last_error: NotionAPIError | None = None

        for attempt in range(self._max_retries + 1):
            try:
                if json_body is None:
                    response = await self._client.request(method, path)
                else:
                    response = await self._client.request(method, path, json=json_body)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = NotionAPIError(f"Notion network error on {method} {path}: {exc}")
                if attempt < self._max_retries:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "Notion network error (%s %s), retry %d/%d in %.2fs: %s",
                        method,
                        path,
                        attempt + 1,
                        self._max_retries,
                        delay,
                        exc,
                    )
                    await self._sleep(delay)
                    continue
                logger.error("Notion network error exhausted retries (%s %s): %s", method, path, exc)
                raise last_error from exc

            if 200 <= response.status_code < 300:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise NotionAPIError(
                        f"Invalid JSON in Notion response for {method} {path}",
                        status_code=response.status_code,
                    ) from exc
                if not isinstance(data, dict):
                    raise NotionAPIError(
                        f"Unexpected Notion response payload type for {method} {path}",
                        status_code=response.status_code,
                    )
                return data

            code, message = _extract_error_details(response)
            error = NotionAPIError(
                f"Notion API {method} {path} failed ({response.status_code}, {code}): {message}",
                status_code=response.status_code,
                code=code,
            )

            should_retry = (
                response.status_code in RETRYABLE_STATUS_CODES or response.status_code >= 500
            )
            if should_retry and attempt < self._max_retries:
                retry_after = (
                    _parse_retry_after(response.headers.get("Retry-After"))
                    if response.status_code == 429
                    else None
                )
                delay = retry_after if retry_after is not None else self._compute_backoff(attempt)
                logger.warning(
                    "Notion API %s %s returned %d (%s), retry %d/%d in %.2fs: %s",
                    method,
                    path,
                    response.status_code,
                    code or "unknown",
                    attempt + 1,
                    self._max_retries,
                    delay,
                    message,
                )
                await self._sleep(delay)
                last_error = error
                continue

            logger.error(
                "Notion API %s %s failed with HTTP %d (%s): %s",
                method,
                path,
                response.status_code,
                code or "unknown",
                message,
            )
            raise error

        assert last_error is not None
        raise last_error

    def _compute_backoff(self, attempt: int) -> float:
        jitter = random.uniform(0.0, 0.25)
        return float(self._base_backoff * (2**attempt) + jitter)

    async def fetch_available_statuses(self) -> list[str]:
        """Fetch all configured status option names for 'Статус' from the Notion data source."""
        path = f"/data_sources/{self._data_source_id}"
        data = await self._request("GET", path)

        properties = data.get("properties")
        if not isinstance(properties, dict):
            return []

        status_prop = properties.get(PROP_STATUS)
        if not isinstance(status_prop, dict):
            return []

        status_cfg = status_prop.get("status")
        if not isinstance(status_cfg, dict):
            return []

        options = status_cfg.get("options")
        if not isinstance(options, list):
            return []

        names: list[str] = []
        seen: set[str] = set()
        for option in options:
            if not isinstance(option, dict):
                continue
            raw_name = option.get("name")
            if isinstance(raw_name, str):
                cleaned = raw_name.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    names.append(cleaned)
        return names

    async def fetch_pending_tasks(
        self,
        allowed_statuses: Sequence[str] = DEFAULT_ALLOWED_STATUSES,
    ) -> list[NotionTask]:
        """Fetch tasks matching allowed_statuses with non-empty 'Для игроков' and empty 'Релиз'."""
        statuses = normalize_statuses(allowed_statuses)
        if len(statuses) == 1:
            status_filter: dict[str, Any] = {
                "property": PROP_STATUS,
                "status": {"equals": statuses[0]},
            }
        else:
            status_filter = {
                "or": [
                    {"property": PROP_STATUS, "status": {"equals": status_name}}
                    for status_name in statuses
                ]
            }

        path = f"/data_sources/{self._data_source_id}/query"
        base_filter = {
            "and": [
                status_filter,
                {"property": PROP_PLAYER_NOTE, "rich_text": {"is_not_empty": True}},
                {"property": PROP_RELEASE, "rich_text": {"is_empty": True}},
            ]
        }

        tasks: list[NotionTask] = []
        cursor: str | None = None
        seen_cursors: set[str] = set()

        while True:
            body: dict[str, Any] = {
                "filter": base_filter,
                "page_size": 100,
            }
            if cursor is not None:
                body["start_cursor"] = cursor

            data = await self._request("POST", path, body)
            results = data.get("results", [])
            if isinstance(results, list):
                for item in results:
                    if isinstance(item, dict):
                        parsed = _parse_task(item)
                        if parsed is not None:
                            tasks.append(parsed)

            has_more = bool(data.get("has_more"))
            next_cursor = data.get("next_cursor")
            if not has_more or not isinstance(next_cursor, str) or not next_cursor:
                break
            if next_cursor in seen_cursors:
                logger.warning("Notion pagination cursor repeated (%s); stopping pagination.", next_cursor)
                break
            seen_cursors.add(next_cursor)
            cursor = next_cursor

        logger.info("Fetched %d pending task(s) from Notion data source.", len(tasks))
        return tasks

    async def set_task_release(self, page_id: str, release_label: str) -> None:
        """Set the 'Релиз' rich_text property on a Notion page."""
        path = f"/pages/{page_id}"
        body = {
            "properties": {
                PROP_RELEASE: {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {
                                "content": release_label[:MAX_NOTION_RICH_TEXT_CHUNK],
                            },
                        }
                    ]
                }
            }
        }
        await self._request("PATCH", path, body)

    async def mark_tasks_released(
        self,
        tasks: Sequence[NotionTask],
        release_label: str,
        *,
        concurrency: int = 3,
    ) -> list[tuple[NotionTask, NotionAPIError]]:
        """Update 'Релиз' on all given tasks, returning a list of (task, error) for failures."""
        semaphore = asyncio.Semaphore(max(1, concurrency))
        failures: list[tuple[NotionTask, NotionAPIError]] = []

        async def _update_one(task: NotionTask) -> None:
            async with semaphore:
                try:
                    await self.set_task_release(task.page_id, release_label)
                except NotionAPIError as exc:
                    logger.error(
                        "Failed to update Notion release for %s (%s): %s",
                        task.display_id,
                        task.page_id,
                        exc,
                    )
                    failures.append((task, exc))

        await asyncio.gather(*(_update_one(task) for task in tasks))
        return failures

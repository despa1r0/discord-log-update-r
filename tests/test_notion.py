from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from bot.models import NotionTask
from bot.notion import (
    NOTION_API_BASE_URL,
    NOTION_API_VERSION,
    NotionAPIError,
    NotionClient,
    PROP_ID,
    PROP_PLAYER_NOTE,
    PROP_RELEASE,
    PROP_STATUS,
    PROP_TITLE,
    PROP_TYPE,
    STATUS_DONE,
)


def _page_json(
    page_id: str,
    number: int,
    title: str,
    task_type: str | None,
    note_parts: list[str],
    *,
    archived: bool = False,
) -> dict:
    return {
        "object": "page",
        "id": page_id,
        "archived": archived,
        "in_trash": False,
        "properties": {
            PROP_TITLE: {
                "type": "title",
                "title": [{"plain_text": title}],
            },
            PROP_ID: {
                "type": "unique_id",
                "unique_id": {"prefix": "PYA", "number": number},
            },
            PROP_STATUS: {
                "type": "status",
                "status": {"name": STATUS_DONE},
            },
            PROP_TYPE: {
                "type": "select",
                "select": {"name": task_type} if task_type else None,
            },
            PROP_PLAYER_NOTE: {
                "type": "rich_text",
                "rich_text": [{"plain_text": part} for part in note_parts],
            },
            PROP_RELEASE: {
                "type": "rich_text",
                "rich_text": [],
            },
        },
    }


def _make_client(
    handler,
    *,
    max_retries: int = 3,
    sleeps: list[float] | None = None,
) -> NotionClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(
        base_url=NOTION_API_BASE_URL,
        headers={
            "Authorization": "Bearer test-token",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        },
        transport=transport,
    )

    async def fake_sleep(delay: float) -> None:
        if sleeps is not None:
            sleeps.append(delay)

    return NotionClient(
        token="test-token",
        data_source_id="ds-123",
        max_retries=max_retries,
        base_backoff=0.1,
        http_client=http_client,
        sleep_func=fake_sleep,
    )


def test_fetch_pending_tasks_pagination_and_filter() -> None:
    calls: list[tuple[str, str, dict, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        calls.append(
            (
                request.method,
                request.url.path,
                body,
                request.headers.get("Notion-Version"),
            )
        )
        if "start_cursor" not in body:
            return httpx.Response(
                200,
                json={
                    "results": [
                        _page_json("p-1", 1, "First", "Фича", ["Drop ", "chances shown."]),
                        _page_json("p-arch", 2, "Archived", "Баг", ["Skip me"], archived=True),
                    ],
                    "has_more": True,
                    "next_cursor": "cursor-2",
                },
            )
        return httpx.Response(
            200,
            json={
                "results": [
                    _page_json("p-3", 3, "Third", "Баг", ["Fixed crash."]),
                ],
                "has_more": False,
                "next_cursor": None,
            },
        )

    async def _run() -> None:
        client = _make_client(handler)
        tasks = await client.fetch_pending_tasks(allowed_statuses=("На проверке", "Готово"))

        assert len(calls) == 2
        assert calls[0][0] == "POST"
        assert calls[0][1] == "/v1/data_sources/ds-123/query"
        assert calls[0][3] == NOTION_API_VERSION
        assert calls[0][2]["filter"] == {
            "and": [
                {
                    "or": [
                        {"property": PROP_STATUS, "status": {"equals": "На проверке"}},
                        {"property": PROP_STATUS, "status": {"equals": STATUS_DONE}},
                    ]
                },
                {"property": PROP_PLAYER_NOTE, "rich_text": {"is_not_empty": True}},
                {"property": PROP_RELEASE, "rich_text": {"is_empty": True}},
            ]
        }
        assert calls[1][2]["start_cursor"] == "cursor-2"

        assert len(tasks) == 2
        assert tasks[0].display_id == "PYA-1"
        assert tasks[0].player_note == "Drop chances shown."
        assert tasks[1].display_id == "PYA-3"
        assert tasks[1].task_type == "Баг"

    asyncio.run(_run())


def test_fetch_pending_tasks_single_status_filter() -> None:
    captured_body: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_body.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"results": [], "has_more": False, "next_cursor": None})

    async def _run() -> None:
        client = _make_client(handler)
        await client.fetch_pending_tasks(allowed_statuses=("Готово",))
        assert captured_body[0]["filter"] == {
            "and": [
                {"property": PROP_STATUS, "status": {"equals": "Готово"}},
                {"property": PROP_PLAYER_NOTE, "rich_text": {"is_not_empty": True}},
                {"property": PROP_RELEASE, "rich_text": {"is_empty": True}},
            ]
        }

    asyncio.run(_run())


def test_fetch_available_statuses_reads_schema() -> None:
    captured_requests: list[tuple[str, str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (request.method, request.url.path, request.headers.get("Notion-Version"))
        )
        return httpx.Response(
            200,
            json={
                "object": "data_source",
                "id": "ds-123",
                "properties": {
                    PROP_STATUS: {
                        "type": "status",
                        "status": {
                            "options": [
                                {"id": "1", "name": "В работе"},
                                {"id": "2", "name": "На проверке"},
                                {"id": "3", "name": "Готово"},
                            ]
                        },
                    }
                },
            },
        )

    async def _run() -> None:
        client = _make_client(handler)
        options = await client.fetch_available_statuses()
        assert captured_requests == [("GET", "/v1/data_sources/ds-123", NOTION_API_VERSION)]
        assert options == ["В работе", "На проверке", "Готово"]

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("status_code", "expected_snippet"),
    [
        (401, "401"),
        (403, "403"),
        (404, "404"),
    ],
)
def test_non_retryable_client_errors(status_code: int, expected_snippet: str) -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code,
            json={"code": "unauthorized", "message": "API token is invalid"},
        )

    async def _run() -> None:
        client = _make_client(handler)
        with pytest.raises(NotionAPIError) as exc_info:
            await client.fetch_pending_tasks()

        assert attempts == 1
        assert exc_info.value.status_code == status_code
        assert expected_snippet in exc_info.value.user_message()

    asyncio.run(_run())


def test_retries_on_429_and_5xx() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "2"},
                json={"code": "rate_limited", "message": "Slow down"},
            )
        if attempts == 2:
            return httpx.Response(
                503,
                json={"code": "service_unavailable", "message": "Temporary outage"},
            )
        return httpx.Response(200, json={"results": [], "has_more": False, "next_cursor": None})

    async def _run() -> None:
        client = _make_client(handler, sleeps=sleeps)
        tasks = await client.fetch_pending_tasks()
        assert tasks == []
        assert attempts == 3
        assert sleeps[0] == 2.0
        assert sleeps[1] >= 0.2

    asyncio.run(_run())


def test_mark_tasks_released_reports_partial_failures() -> None:
    patched: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        patched.append((request.url.path, body))
        if request.url.path.endswith("/p-fail"):
            return httpx.Response(404, json={"code": "object_not_found", "message": "Missing"})
        return httpx.Response(200, json={"id": "ok"})

    tasks = [
        NotionTask("p-ok-1", "PYA-1", 1, "T1", "Фича", "Line 1"),
        NotionTask("p-fail", "PYA-2", 2, "T2", "Баг", "Line 2"),
        NotionTask("p-ok-3", "PYA-3", 3, "T3", "Баланс", "Line 3"),
    ]

    async def _run() -> None:
        client = _make_client(handler)
        failures = await client.mark_tasks_released(tasks, "Update 14.12 · 2026-12-14 19:00")

        assert len(patched) == 3
        assert len(failures) == 1
        assert failures[0][0].display_id == "PYA-2"
        # Verify PATCH payload structure
        _, sample_body = patched[0]
        assert sample_body == {
            "properties": {
                PROP_RELEASE: {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {"content": "Update 14.12 · 2026-12-14 19:00"},
                        }
                    ]
                }
            }
        }

    asyncio.run(_run())

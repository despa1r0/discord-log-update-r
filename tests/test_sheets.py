from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from bot.models import Task
from bot.sheets import (
    GOOGLE_SHEETS_API_BASE_URL,
    GoogleSheetsAPIError,
    GoogleSheetsClient,
    _col_index_to_letter,
)


def _make_sheets_client(
    handler,
    *,
    sheet_name: str | None = None,
    sleeps: list[float] | None = None,
) -> GoogleSheetsClient:
    transport = httpx.MockTransport(handler)
    http_client = httpx.AsyncClient(
        base_url=GOOGLE_SHEETS_API_BASE_URL,
        transport=transport,
    )

    async def fake_token() -> str:
        return "test-google-access-token"

    async def fake_sleep(delay: float) -> None:
        if sleeps is not None:
            sleeps.append(delay)

    return GoogleSheetsClient(
        spreadsheet_id="sheet-id-123",
        sheet_name=sheet_name,
        max_retries=3,
        base_backoff=0.1,
        http_client=http_client,
        token_provider=fake_token,
        sleep_func=fake_sleep,
    )


def test_col_index_to_letter() -> None:
    assert _col_index_to_letter(0) == "A"
    assert _col_index_to_letter(5) == "F"
    assert _col_index_to_letter(25) == "Z"
    assert _col_index_to_letter(26) == "AA"
    assert _col_index_to_letter(27) == "AB"


def test_fetch_pending_tasks_resolves_first_sheet_and_filters_rows() -> None:
    requests_seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append((request.method, request.url.path))
        assert request.headers.get("Authorization") == "Bearer test-google-access-token"

        if request.url.path == "/v4/spreadsheets/sheet-id-123":
            return httpx.Response(
                200,
                json={"sheets": [{"properties": {"title": "Задачи"}}]},
            )
        if "/values/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "values": [
                        ["Задача", "ID", "Статус", "Тип", "Для игроков", "Релиз"],
                        ["T1", "PYA-12", "Готово", "Фича", "New filament added.", ""],
                        ["T2", "PYA-15", "на проверке", "Баг", "Fixed crash."],
                        ["T3", "PYA-16", "В работе", "Фича", "Not ready yet.", ""],
                        ["T4", "PYA-17", "Готово", "Баланс", "Already released.", "Update 10.12"],
                        ["T5", "", "Готово", "Баланс", "Faster print speed.", ""],
                        ["T6", "PYA-19", "Готово", "Баг", "   ", ""],
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async def _run() -> None:
        client = _make_sheets_client(handler)
        tasks = await client.fetch_pending_tasks(allowed_statuses=("На проверке", "Готово"))

        assert len(tasks) == 3
        assert tasks[0].display_id == "PYA-12"
        assert tasks[0].id_number == 12
        assert tasks[0].page_id == "'Задачи'!F2"
        assert tasks[0].task_type == "Фича"

        assert tasks[1].display_id == "PYA-15"
        assert tasks[1].id_number == 15
        assert tasks[1].page_id == "'Задачи'!F3"
        assert tasks[1].task_type == "Баг"

        # Empty ID cell falls back to ROW-<row_number>
        assert tasks[2].display_id == "ROW-6"
        assert tasks[2].id_number == 6
        assert tasks[2].page_id == "'Задачи'!F6"

    asyncio.run(_run())


def test_fetch_pending_tasks_raises_on_missing_required_columns() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"values": [["Задача", "ID", "Статус"]]},
        )

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Tasks")
        with pytest.raises(GoogleSheetsAPIError) as exc_info:
            await client.fetch_pending_tasks()
        assert exc_info.value.code == "missing_columns"
        assert "Для игроков" in exc_info.value.user_message()
        assert "Релиз" in exc_info.value.user_message()

    asyncio.run(_run())


def test_fetch_available_statuses_merges_dropdown_and_column_values() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/values/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "values": [
                        ["Задача", "Статус", "Для игроков", "Релиз"],
                        ["T1", "В работе", "a", ""],
                        ["T2", "Архив", "b", ""],
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "sheets": [
                    {
                        "data": [
                            {
                                "rowData": [
                                    {
                                        "values": [
                                            {
                                                "dataValidation": {
                                                    "condition": {
                                                        "type": "ONE_OF_LIST",
                                                        "values": [
                                                            {"userEnteredValue": "В работе"},
                                                            {"userEnteredValue": "На проверке"},
                                                            {"userEnteredValue": "Готово"},
                                                        ],
                                                    }
                                                }
                                            }
                                        ]
                                    }
                                ]
                            }
                        ]
                    }
                ]
            },
        )

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Tasks")
        statuses = await client.fetch_available_statuses()
        assert statuses == ["В работе", "На проверке", "Готово", "Архив"]

    asyncio.run(_run())


REAL_HEADER = [
    "ID", "Задача", "Статус", "Тип", "Область", "Приоритет",
    "Исполнитель", "Сделано", "Обновлено", "Для игроков", "Релиз",
]


def test_mark_tasks_released_relocates_moved_rows_by_id() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/values/" in request.url.path:
            # Rows were re-sorted after the preview: PYA-15 is now above PYA-12
            return httpx.Response(
                200,
                json={
                    "values": [
                        ["Задача", "ID", "Статус", "Тип", "Для игроков", "Релиз"],
                        ["T2", "PYA-15", "Готово", "Баг", "Line 2", ""],
                        ["T0", "PYA-1", "Бэклог", "Баг", "", ""],
                        ["T1", "PYA-12", "Готово", "Фича", "Line 1", ""],
                    ]
                },
            )
        assert request.method == "POST"
        assert request.url.path == "/v4/spreadsheets/sheet-id-123/values:batchUpdate"
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"totalUpdatedCells": 3})

    tasks = [
        Task("'Задачи'!F2", "PYA-12", 12, "T1", "Фича", "Line 1"),
        Task("'Задачи'!F3", "PYA-15", 15, "T2", "Баг", "Line 2"),
        Task("'Задачи'!F7", "ROW-7", 7, "T7", "Баг", "No id row"),
    ]

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Задачи")
        failures = await client.mark_tasks_released(tasks, "Update 15.12 · 2026-12-15 10:30")
        assert failures == []
        assert captured == [
            {
                "valueInputOption": "RAW",
                "data": [
                    {"range": "'Задачи'!F4", "values": [["Update 15.12 · 2026-12-15 10:30"]]},
                    {"range": "'Задачи'!F2", "values": [["Update 15.12 · 2026-12-15 10:30"]]},
                    # Row without ID keeps the cell captured at fetch time
                    {"range": "'Задачи'!F7", "values": [["Update 15.12 · 2026-12-15 10:30"]]},
                ],
            }
        ]

    asyncio.run(_run())


def test_mark_tasks_released_falls_back_to_cached_cells_when_reread_fails() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(403, json={"error": {"status": "PERMISSION_DENIED", "message": "no"}})
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={})

    tasks = [Task("'Задачи'!K11", "10", 10, "T", "Фича", "Line")]

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Задачи")
        assert await client.mark_tasks_released(tasks, "L") == []
        assert captured[0]["data"][0]["range"] == "'Задачи'!K11"

    asyncio.run(_run())


def test_auto_detects_tasks_tab_when_first_tab_is_summary() -> None:
    """Mirrors the real spreadsheet: 'Сводка' first, tasks on 'Задачи', numeric IDs."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v4/spreadsheets/sheet-id-123":
            return httpx.Response(
                200,
                json={
                    "sheets": [
                        {"properties": {"title": "Сводка"}},
                        {"properties": {"title": "Задачи"}},
                        {"properties": {"title": "Источник"}},
                    ]
                },
            )
        if path.endswith("/values:batchGet"):
            assert request.url.params.get_list("ranges") == [
                "'Сводка'!1:1",
                "'Задачи'!1:1",
                "'Источник'!1:1",
            ]
            return httpx.Response(
                200,
                json={
                    "valueRanges": [
                        {"values": [["PRINT YOUR ANIMAL: готовность проекта"]]},
                        {"values": [REAL_HEADER]},
                        {"values": [["Куда записано", "Источник", "Объект"]]},
                    ]
                },
            )
        if "/values/" in path:
            assert "%D0%97%D0%B0%D0%B4%D0%B0%D1%87%D0%B8" in str(request.url)  # 'Задачи'
            return httpx.Response(
                200,
                json={
                    "values": [
                        REAL_HEADER,
                        ["1", "Шансы пэтов", "Бэклог", "Правила Roblox", "Пэты", "Срочно", "", "", "14.12.2026 18:30"],
                        ["10", "Карта мира", "Готово", "Фича", "Мир", "", "", "", "14.12.2026 21:33",
                         "New world with mountains", "Update 14.12 · 2026-12-14 21:33"],
                        ["22", "Звуки", "На проверке", "Фича", "Геймплей", "Средний", "despair",
                         "14.12.2026 21:15", "14.12.2026 21:31", "New sound effects.", ""],
                        ["23", "Баланс медведя", "Готово", "Баланс", "Удержание", "", "", "", "",
                         "Bear income reduced"],
                    ]
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    async def _run() -> None:
        client = _make_sheets_client(handler)
        tasks = await client.fetch_pending_tasks(allowed_statuses=("На проверке", "Готово"))
        assert [(t.display_id, t.id_number, t.task_type, t.page_id) for t in tasks] == [
            ("22", 22, "Фича", "'Задачи'!K4"),
            ("23", 23, "Баланс", "'Задачи'!K5"),
        ]
        assert tasks[0].player_note == "New sound effects."

    asyncio.run(_run())


@pytest.mark.parametrize(
    ("status_code", "expected_snippet"),
    [
        (401, "401"),
        (403, "403"),
        (404, "404"),
    ],
)
def test_sheets_non_retryable_errors(status_code: int, expected_snippet: str) -> None:
    attempts = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            status_code,
            json={"error": {"code": status_code, "status": "PERMISSION_DENIED", "message": "Denied"}},
        )

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Tasks")
        with pytest.raises(GoogleSheetsAPIError) as exc_info:
            await client.fetch_pending_tasks()
        assert attempts == 1
        assert expected_snippet in exc_info.value.user_message()

    asyncio.run(_run())


def test_sheets_retries_on_429_and_5xx() -> None:
    attempts = 0
    sleeps: list[float] = []

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "1"}, json={"error": {"message": "Quota"}})
        if attempts == 2:
            return httpx.Response(503, json={"error": {"message": "Unavailable"}})
        return httpx.Response(200, json={"values": [["Задача", "Статус", "Для игроков", "Релиз"]]})

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Tasks", sleeps=sleeps)
        tasks = await client.fetch_pending_tasks()
        assert tasks == []
        assert attempts == 3
        assert sleeps[0] == 1.0

    asyncio.run(_run())


def test_parse_spreadsheet_id_from_link_or_bare_id() -> None:
    from bot.sheets import parse_spreadsheet_id

    sheet_id = "1EK7CZA-1-im7zRWLP5KsjlhHl75LF3zpI7ALbddiSzQ"
    assert parse_spreadsheet_id(f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit?gid=1#gid=1") == sheet_id
    assert parse_spreadsheet_id(f"  {sheet_id}  ") == sheet_id
    with pytest.raises(ValueError):
        parse_spreadsheet_id("https://example.com/not-a-sheet")


def test_client_factory_caches_clients_and_shares_http_pool() -> None:
    from bot.sheets import SheetsClientFactory

    async def fake_token() -> str:
        return "t"

    async def _run() -> None:
        factory = SheetsClientFactory(token_provider=fake_token, service_account_email="bot@x.iam.gserviceaccount.com")
        a1 = factory.client_for("sheet-A")
        a2 = factory.client_for("sheet-A")
        a_named = factory.client_for("sheet-A", "Задачи")
        b = factory.client_for("sheet-B")
        assert a1 is a2
        assert a1 is not a_named and a1 is not b
        assert a1._client is b._client  # shared connection pool
        assert factory.service_account_email.endswith("gserviceaccount.com")
        await factory.aclose()

    asyncio.run(_run())


def test_inspect_reports_tab_rows_and_statuses() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/values/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "values": [
                        REAL_HEADER,
                        ["1", "A", "Бэклог", "Баг"],
                        ["2", "B", "Готово", "Фича", "", "", "", "", "", "Note", ""],
                        [],
                    ]
                },
            )
        return httpx.Response(200, json={"sheets": []})

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Задачи")
        info = await client.inspect()
        assert info.sheet_title == "Задачи"
        assert info.task_rows == 2
        assert info.statuses == ("Бэклог", "Готово")

    asyncio.run(_run())


def test_inspect_rejects_sheet_without_required_columns() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"values": [["PRINT YOUR ANIMAL: готовность проекта"]]})

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Сводка")
        with pytest.raises(GoogleSheetsAPIError) as exc_info:
            await client.inspect()
        assert "Сводка" in exc_info.value.user_message()

    asyncio.run(_run())


def test_append_task_writes_raw_row_with_next_id_and_optional_columns() -> None:
    appended: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.url.path.endswith(":append")
            assert request.url.params["valueInputOption"] == "RAW"
            assert request.url.params["insertDataOption"] == "INSERT_ROWS"
            appended.append(json.loads(request.content))
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "values": [
                    ["ID", "Задача", "Описание", "Статус", "Тип", "Источник", "Обновлено", "Для игроков", "Релиз"],
                    ["7", "A", "", "Готово"],
                    ["41", "B", "", "Бэклог"],
                    ["x", "C", "", "Бэклог"],
                ]
            },
        )

    async def _run() -> str:
        client = _make_sheets_client(handler, sheet_name="Задачи")
        try:
            return await client.append_task(
                title="=HYPERLINK(1)",
                details="steps",
                reporter="Discord /bug: p (5)",
                status="Новый",
                task_type="Баг",
                updated_at="17.12.2026 13:00",
            )
        finally:
            await client.aclose()

    assert asyncio.run(_run()) == "42"
    assert appended[0]["values"] == [
        ["42", "=HYPERLINK(1)", "steps", "Новый", "Баг", "Discord /bug: p (5)", "17.12.2026 13:00"]
    ]


def test_append_task_without_optional_columns_puts_details_into_title() -> None:
    appended: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            appended.append(json.loads(request.content))
            return httpx.Response(200, json={})
        return httpx.Response(200, json={"values": [["Задача", "Статус", "Для игроков", "Релиз"]]})

    async def _run() -> str:
        client = _make_sheets_client(handler, sheet_name="Задачи")
        try:
            return await client.append_task(
                title="Crash", details="on phone", reporter="Discord /bug: p (5)",
                status="Новый", task_type="Баг", updated_at="",
            )
        finally:
            await client.aclose()

    assert asyncio.run(_run()) == "ROW-2"
    assert appended[0]["values"] == [["Crash\non phone\nDiscord /bug: p (5)", "Новый"]]


def test_append_task_is_not_retried_on_network_error() -> None:
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "POST":
            posts += 1
            raise httpx.ReadTimeout("timeout", request=request)
        return httpx.Response(200, json={"values": [["Задача", "Статус", "Для игроков", "Релиз"]]})

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Задачи")
        try:
            with pytest.raises(GoogleSheetsAPIError):
                await client.append_task(
                    title="Crash", details="", reporter="r", status="Новый", task_type="Баг", updated_at="",
                )
        finally:
            await client.aclose()

    asyncio.run(_run())
    assert posts == 1


def test_auto_detected_tab_is_detected_again_after_rename() -> None:
    tabs = ["Задачи"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v4/spreadsheets/sheet-id-123":
            return httpx.Response(200, json={"sheets": [{"properties": {"title": t}} for t in tabs]})
        if "/values/" in request.url.path:
            requested = request.url.path.split("/values/")[1]
            if tabs[0] not in requested:
                return httpx.Response(400, json={"error": {"code": 400, "message": "Unable to parse range"}})
            return httpx.Response(
                200,
                json={"values": [["Задача", "ID", "Статус", "Тип", "Для игроков", "Релиз"],
                                 ["T", "1", "Готово", "Фича", "Note", ""]]},
            )
        return httpx.Response(404)

    async def _run() -> None:
        client = _make_sheets_client(handler)
        try:
            assert len(await client.fetch_pending_tasks(["Готово"])) == 1
            tabs[0] = "Tasks"
            assert len(await client.fetch_pending_tasks(["Готово"])) == 1
        finally:
            await client.aclose()

    asyncio.run(_run())


def test_configured_tab_is_not_silently_replaced() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"code": 400, "message": "Unable to parse range"}})

    async def _run() -> None:
        client = _make_sheets_client(handler, sheet_name="Old")
        try:
            with pytest.raises(GoogleSheetsAPIError):
                await client.fetch_pending_tasks(["Готово"])
        finally:
            await client.aclose()

    asyncio.run(_run())

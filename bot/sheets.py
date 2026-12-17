from __future__ import annotations

import asyncio
import base64
import json
import logging
import random
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from .models import Task
from .settings import DEFAULT_ALLOWED_STATUSES, normalize_statuses
from .source import DataSourceError

logger = logging.getLogger(__name__)

GOOGLE_SHEETS_API_BASE_URL = "https://sheets.googleapis.com/v4"
GOOGLE_SHEETS_SCOPES = ("https://www.googleapis.com/auth/spreadsheets",)

# Exact Russian column headers expected in row 1
COL_TITLE = "Задача"
COL_ID = "ID"
COL_STATUS = "Статус"
COL_TYPE = "Тип"
COL_PLAYER_NOTE = "Для игроков"
COL_RELEASE = "Релиз"
# Optional columns filled by /bug reports when the sheet has them
COL_DESCRIPTION = "Описание"
COL_SOURCE = "Источник"
COL_UPDATED = "Обновлено"

REQUIRED_COLUMNS = (COL_STATUS, COL_PLAYER_NOTE, COL_RELEASE)
ROW_ID_PREFIX = "ROW-"
SPREADSHEET_URL_RE = re.compile(r"/spreadsheets/d/([a-zA-Z0-9_-]+)")
SPREADSHEET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{20,}$")
A1_ROW_RE = re.compile(r"!([A-Z]+)(\d+)$")
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
TRAILING_INT_RE = re.compile(r"(\d+)$")


class GoogleSheetsAPIError(DataSourceError):
    """Error raised when a Google Sheets API request or configuration fails."""

    def user_message(self) -> str:
        if self.status_code == 401:
            return (
                "Ошибка авторизации Google Sheets (401): ключ сервисного аккаунта бота недействителен. "
                "Сообщите владельцу бота."
            )
        if self.status_code == 403:
            return (
                "Нет доступа к Google Sheets (403): расшарьте таблицу на email сервисного аккаунта "
                "с правами Редактор и проверьте, что включён Google Sheets API."
            )
        if self.status_code == 404:
            return (
                "Google-таблица или лист не найдены (404): проверьте ссылку и имя листа "
                "в /setup sheet."
            )
        if self.status_code == 429:
            return "Google Sheets API ограничил частоту запросов (429). Попробуйте чуть позже."
        if self.status_code is not None and self.status_code >= 500:
            return f"Серверная ошибка Google Sheets API ({self.status_code}). Попробуйте чуть позже."
        if self.code == "missing_columns":
            return str(self)
        if self.status_code is not None:
            return f"Ошибка Google Sheets API (HTTP {self.status_code}). Подробности в логах."
        return "Не удалось связаться с Google Sheets API (сетевая ошибка или тайм-аут). Попробуйте позже."


@dataclass(frozen=True, slots=True)
class _HttpxResponseAdapter:
    status: int
    headers: dict[str, str]
    data: bytes


class _HttpxAuthRequest:
    """Minimal google.auth.transport.Request implementation backed by httpx."""

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = 20.0,
        **_kwargs: Any,
    ) -> _HttpxResponseAdapter:
        with httpx.Client(timeout=timeout or 20.0) as client:
            resp = client.request(method, url, content=body, headers=headers)
            return _HttpxResponseAdapter(
                status=resp.status_code,
                headers=dict(resp.headers),
                data=resp.content,
            )


def _col_index_to_letter(index: int) -> str:
    """Convert 0-based column index to A1 column letters (0 -> 'A', 26 -> 'AA')."""
    if index < 0:
        raise ValueError(f"Column index must be >= 0, got {index}")
    letters: list[str] = []
    n = index + 1
    while n > 0:
        n, rem = divmod(n - 1, 26)
        letters.append(chr(ord("A") + rem))
    return "".join(reversed(letters))


def _quote_sheet_title(title: str) -> str:
    escaped = title.replace("'", "''")
    return f"'{escaped}'"


def _parse_id_number(display_id: str, fallback_row: int) -> int:
    match = TRAILING_INT_RE.search(display_id.strip())
    if match:
        return int(match.group(1))
    return fallback_row


def _load_service_account_info(
    *,
    service_account_file: Path | None,
    service_account_json: str | None,
) -> dict[str, Any]:
    raw_text: str | None = None
    if service_account_json:
        candidate = service_account_json.strip()
        if candidate.startswith("{"):
            raw_text = candidate
        else:
            try:
                raw_text = base64.b64decode(candidate).decode("utf-8")
            except Exception as exc:
                raise GoogleSheetsAPIError(
                    f"GOOGLE_SERVICE_ACCOUNT_JSON is neither valid JSON nor base64 JSON: {exc}",
                    status_code=401,
                ) from exc
    elif service_account_file is not None:
        try:
            raw_text = service_account_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise GoogleSheetsAPIError(
                f"Cannot read GOOGLE_SERVICE_ACCOUNT_FILE ({service_account_file}): {exc}",
                status_code=401,
            ) from exc
    else:
        raise GoogleSheetsAPIError(
            "No Google Service Account credentials configured.",
            status_code=401,
        )

    try:
        parsed = json.loads(raw_text)
    except ValueError as exc:
        raise GoogleSheetsAPIError(
            f"Invalid JSON in Google Service Account credentials: {exc}",
            status_code=401,
        ) from exc

    if not isinstance(parsed, dict) or "client_email" not in parsed or "private_key" not in parsed:
        raise GoogleSheetsAPIError(
            "Google Service Account JSON is missing 'client_email' or 'private_key'.",
            status_code=401,
        )
    return parsed


def parse_spreadsheet_id(text: str) -> str:
    """Extract the spreadsheet ID from a Google Sheets link, or accept a bare ID."""
    cleaned = text.strip()
    match = SPREADSHEET_URL_RE.search(cleaned)
    if match:
        return match.group(1)
    if SPREADSHEET_ID_RE.fullmatch(cleaned):
        return cleaned
    raise ValueError(
        "Не похоже на ссылку на Google-таблицу. Нужна ссылка вида "
        "https://docs.google.com/spreadsheets/d/<ID>/edit"
    )


class GoogleServiceAccountAuth:
    """Shared Service Account OAuth2 token source for all spreadsheets."""

    def __init__(
        self,
        *,
        service_account_file: Path | None = None,
        service_account_json: str | None = None,
    ) -> None:
        info = _load_service_account_info(
            service_account_file=service_account_file,
            service_account_json=service_account_json,
        )
        from google.oauth2 import service_account  # lazy import

        self.client_email: str = str(info.get("client_email", ""))
        self._credentials = service_account.Credentials.from_service_account_info(
            info,
            scopes=list(GOOGLE_SHEETS_SCOPES),
        )
        self._lock = asyncio.Lock()
        logger.info("Loaded Google Service Account %s.", self.client_email)

    async def get_token(self) -> str:
        async with self._lock:
            if not self._credentials.valid or not self._credentials.token:
                try:
                    await asyncio.to_thread(self._credentials.refresh, _HttpxAuthRequest())
                except Exception as exc:
                    logger.error("Failed to refresh Google OAuth2 access token: %s", exc)
                    raise GoogleSheetsAPIError(
                        f"Google OAuth2 token refresh failed: {exc}",
                        status_code=401,
                    ) from exc
            return str(self._credentials.token)


@dataclass(frozen=True, slots=True)
class SheetInfo:
    """Result of checking a spreadsheet during /setup."""

    sheet_title: str
    task_rows: int
    statuses: tuple[str, ...]


def _build_header_map(header_row: Sequence[str]) -> dict[str, int]:
    """Map normalized lowercase header names to 0-based column indices."""
    mapping: dict[str, int] = {}
    for idx, cell in enumerate(header_row):
        name = str(cell).strip().casefold()
        if name and name not in mapping:
            mapping[name] = idx
    return mapping


def _extract_error_details(response: httpx.Response) -> tuple[str | None, str]:
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        return None, text[:300] if text else f"HTTP {response.status_code}"

    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = err.get("status") or err.get("code")
            message = err.get("message")
            return (
                str(code) if code is not None else None,
                str(message) if message is not None else f"HTTP {response.status_code}",
            )
    return None, f"HTTP {response.status_code}"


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


class GoogleSheetsClient:
    """Async Google Sheets API v4 client using Service Account OAuth2."""

    source_name = "Google Sheets"

    def __init__(
        self,
        spreadsheet_id: str,
        *,
        sheet_name: str | None = None,
        service_account_file: Path | None = None,
        service_account_json: str | None = None,
        timeout: float = 20.0,
        max_retries: int = 3,
        base_backoff: float = 1.0,
        http_client: httpx.AsyncClient | None = None,
        token_provider: Callable[[], Awaitable[str]] | None = None,
        sleep_func: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._spreadsheet_id = spreadsheet_id
        self._sheet_name = sheet_name.strip() if sheet_name and sheet_name.strip() else None
        # True when the tab was given explicitly; otherwise it is auto-detected and may be re-detected
        self._sheet_name_configured = self._sheet_name is not None
        self._max_retries = max_retries
        self._base_backoff = base_backoff
        self._sleep = sleep_func
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(
            base_url=GOOGLE_SHEETS_API_BASE_URL,
            timeout=httpx.Timeout(timeout),
        )
        if token_provider is None:
            token_provider = GoogleServiceAccountAuth(
                service_account_file=service_account_file,
                service_account_json=service_account_json,
            ).get_token
        self._token_provider = token_provider

    @property
    def spreadsheet_id(self) -> str:
        return self._spreadsheet_id

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def _get_access_token(self) -> str:
        return await self._token_provider()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        retry_network_errors: bool = True,
    ) -> dict[str, Any]:
        """Send a request with retries.

        retry_network_errors=False is for non-idempotent writes (appending a row): a timeout may mean the
        write already happened, and retrying would duplicate it.
        """
        last_error: GoogleSheetsAPIError | None = None

        for attempt in range(self._max_retries + 1):
            token = await self._get_access_token()
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            try:
                if json_body is None:
                    response = await self._client.request(
                        method,
                        path,
                        params=params,
                        headers=headers,
                    )
                else:
                    response = await self._client.request(
                        method,
                        path,
                        params=params,
                        json=json_body,
                        headers=headers,
                    )
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = GoogleSheetsAPIError(
                    f"Google Sheets network error on {method} {path}: {exc}"
                )
                if attempt < self._max_retries and retry_network_errors:
                    delay = self._compute_backoff(attempt)
                    logger.warning(
                        "Google Sheets network error (%s %s), retry %d/%d in %.2fs: %s",
                        method,
                        path,
                        attempt + 1,
                        self._max_retries,
                        delay,
                        exc,
                    )
                    await self._sleep(delay)
                    continue
                logger.error(
                    "Google Sheets network error exhausted retries (%s %s): %s",
                    method,
                    path,
                    exc,
                )
                raise last_error from exc

            if 200 <= response.status_code < 300:
                try:
                    data = response.json()
                except ValueError as exc:
                    raise GoogleSheetsAPIError(
                        f"Invalid JSON in Google Sheets response for {method} {path}",
                        status_code=response.status_code,
                    ) from exc
                if not isinstance(data, dict):
                    raise GoogleSheetsAPIError(
                        f"Unexpected Google Sheets payload type for {method} {path}",
                        status_code=response.status_code,
                    )
                return data

            code, message = _extract_error_details(response)
            error = GoogleSheetsAPIError(
                f"Google Sheets API {method} {path} failed ({response.status_code}, {code}): {message}",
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
                    "Google Sheets API %s %s returned %d (%s), retry %d/%d in %.2fs: %s",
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
                "Google Sheets API %s %s failed with HTTP %d (%s): %s",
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

    async def _resolve_sheet_title(self) -> str:
        """Return the configured tab, or auto-detect the tab whose row 1 has the required columns."""
        if self._sheet_name:
            return self._sheet_name

        data = await self._request(
            "GET",
            f"/spreadsheets/{self._spreadsheet_id}",
            params={"fields": "sheets.properties.title"},
        )
        titles: list[str] = []
        for sheet in data.get("sheets") or []:
            props = sheet.get("properties") if isinstance(sheet, dict) else None
            title = props.get("title") if isinstance(props, dict) else None
            if isinstance(title, str) and title.strip():
                titles.append(title)
        if not titles:
            raise GoogleSheetsAPIError(
                "Google Spreadsheet contains no sheets.",
                status_code=404,
            )

        chosen = titles[0]
        if len(titles) > 1:
            # Read the header row of every tab in one request and pick the first with all required columns
            headers = await self._request(
                "GET",
                f"/spreadsheets/{self._spreadsheet_id}/values:batchGet",
                params={
                    "ranges": [f"{_quote_sheet_title(title)}!1:1" for title in titles],
                    "valueRenderOption": "FORMATTED_VALUE",
                },
            )
            value_ranges = headers.get("valueRanges") or []
            for title, value_range in zip(titles, value_ranges):
                values = value_range.get("values") if isinstance(value_range, dict) else None
                header_row = values[0] if isinstance(values, list) and values else []
                header_map = _build_header_map([str(cell) for cell in header_row])
                if all(col.casefold() in header_map for col in REQUIRED_COLUMNS):
                    chosen = title
                    break
            else:
                logger.warning(
                    "No Google Sheet tab has all required columns (%s); falling back to the first tab %r. "
                    "Set the tab explicitly with /setup sheet.",
                    ", ".join(REQUIRED_COLUMNS),
                    chosen,
                )

        self._sheet_name = chosen
        logger.info("Resolved Google Sheet tab with tasks: %r (tabs: %s)", chosen, ", ".join(titles))
        return chosen

    async def _read_all_rows(self) -> tuple[str, list[list[str]]]:
        try:
            return await self._read_all_rows_once()
        except GoogleSheetsAPIError as exc:
            # An auto-detected tab may have been renamed or deleted: detect it again once
            if exc.status_code != 400 or self._sheet_name_configured or self._sheet_name is None:
                raise
            logger.warning(
                "Reading tab %r of spreadsheet %s failed (%s); detecting the tasks tab again.",
                self._sheet_name,
                self._spreadsheet_id,
                exc,
            )
            self._sheet_name = None
            return await self._read_all_rows_once()

    async def _read_all_rows_once(self) -> tuple[str, list[list[str]]]:
        sheet_title = await self._resolve_sheet_title()
        a1_range = f"{_quote_sheet_title(sheet_title)}!A:ZZ"
        encoded_range = quote(a1_range, safe="")
        data = await self._request(
            "GET",
            f"/spreadsheets/{self._spreadsheet_id}/values/{encoded_range}",
            params={"valueRenderOption": "FORMATTED_VALUE"},
        )
        raw_values = data.get("values")
        if not isinstance(raw_values, list):
            return sheet_title, []
        rows: list[list[str]] = []
        for row in raw_values:
            if isinstance(row, list):
                rows.append([str(cell) for cell in row])
        return sheet_title, rows

    def _require_headers(self, header_map: dict[str, int], sheet_title: str = "") -> None:
        missing = [col for col in REQUIRED_COLUMNS if col.casefold() not in header_map]
        if missing:
            where = f" (лист «{sheet_title}»)" if sheet_title else ""
            raise GoogleSheetsAPIError(
                f"В первой строке Google-таблицы{where} не найдены обязательные колонки: "
                + ", ".join(missing)
                + ". Проверьте заголовки или укажите нужный лист в /setup sheet.",
                code="missing_columns",
            )

    async def fetch_pending_tasks(
        self,
        allowed_statuses: Sequence[str] = DEFAULT_ALLOWED_STATUSES,
    ) -> list[Task]:
        """Fetch rows matching allowed_statuses with non-empty 'Для игроков' and empty 'Релиз'."""
        statuses = normalize_statuses(allowed_statuses)
        allowed_fold = {status.casefold() for status in statuses}

        sheet_title, rows = await self._read_all_rows()
        if not rows:
            return []

        header_map = _build_header_map(rows[0])
        self._require_headers(header_map, sheet_title)

        idx_title = header_map.get(COL_TITLE.casefold())
        idx_id = header_map.get(COL_ID.casefold())
        idx_status = header_map[COL_STATUS.casefold()]
        idx_type = header_map.get(COL_TYPE.casefold())
        idx_player_note = header_map[COL_PLAYER_NOTE.casefold()]
        idx_release = header_map[COL_RELEASE.casefold()]
        release_col_letter = _col_index_to_letter(idx_release)
        quoted_sheet = _quote_sheet_title(sheet_title)

        def _cell(row: list[str], idx: int | None) -> str:
            if idx is None or idx >= len(row):
                return ""
            return row[idx]

        tasks: list[Task] = []
        for row_offset, row in enumerate(rows[1:], start=2):
            status_val = _cell(row, idx_status).strip()
            if status_val.casefold() not in allowed_fold:
                continue

            player_note = _cell(row, idx_player_note)
            if not player_note.strip():
                continue

            release_val = _cell(row, idx_release).strip()
            if release_val:
                continue

            raw_id = _cell(row, idx_id).strip()
            display_id = raw_id or f"{ROW_ID_PREFIX}{row_offset}"
            id_number = _parse_id_number(display_id, row_offset)
            task_title = _cell(row, idx_title).strip()
            raw_type = _cell(row, idx_type).strip() or None
            release_cell_a1 = f"{quoted_sheet}!{release_col_letter}{row_offset}"

            tasks.append(
                Task(
                    page_id=release_cell_a1,
                    display_id=display_id,
                    id_number=id_number,
                    title=task_title,
                    task_type=raw_type,
                    player_note=player_note,
                )
            )

        logger.info("Fetched %d pending task(s) from Google Sheets tab %r.", len(tasks), sheet_title)
        return tasks

    async def inspect(self) -> SheetInfo:
        """Check access and required columns; used by /setup to validate a spreadsheet."""
        sheet_title, rows = await self._read_all_rows()
        if not rows:
            raise GoogleSheetsAPIError(
                f"Лист «{sheet_title}» пустой: в первой строке должны быть заголовки колонок.",
                code="missing_columns",
            )
        self._require_headers(_build_header_map(rows[0]), sheet_title)
        statuses = await self.fetch_available_statuses()
        return SheetInfo(
            sheet_title=sheet_title,
            task_rows=sum(1 for row in rows[1:] if any(cell.strip() for cell in row)),
            statuses=tuple(statuses),
        )

    async def fetch_available_statuses(self) -> list[str]:
        """Collect status options from Google Sheets data validation (row 2) and column values."""
        sheet_title, rows = await self._read_all_rows()
        if not rows:
            return []

        header_map = _build_header_map(rows[0])
        idx_status = header_map.get(COL_STATUS.casefold())
        if idx_status is None:
            return []

        options: list[str] = []
        seen: set[str] = set()

        # 1. Try reading Google Sheets dropdown Data Validation on cell <StatusCol>2
        status_col_letter = _col_index_to_letter(idx_status)
        validation_range = f"{_quote_sheet_title(sheet_title)}!{status_col_letter}2"
        try:
            meta = await self._request(
                "GET",
                f"/spreadsheets/{self._spreadsheet_id}",
                params={
                    "ranges": validation_range,
                    "fields": "sheets.data.rowData.values.dataValidation",
                },
            )
            for sheet in meta.get("sheets", []):
                if not isinstance(sheet, dict):
                    continue
                for grid in sheet.get("data", []):
                    if not isinstance(grid, dict):
                        continue
                    for row_data in grid.get("rowData", []):
                        if not isinstance(row_data, dict):
                            continue
                        for cell in row_data.get("values", []):
                            if not isinstance(cell, dict):
                                continue
                            dv = cell.get("dataValidation")
                            if not isinstance(dv, dict):
                                continue
                            cond = dv.get("condition")
                            if not isinstance(cond, dict) or cond.get("type") != "ONE_OF_LIST":
                                continue
                            for val in cond.get("values", []):
                                if isinstance(val, dict):
                                    raw = str(val.get("userEnteredValue", "")).strip()
                                    if raw and raw not in seen:
                                        seen.add(raw)
                                        options.append(raw)
        except GoogleSheetsAPIError as exc:
            logger.debug("Could not fetch data validation for Google Sheets statuses: %s", exc)

        # 2. Merge distinct values actually used in the Status column
        for row in rows[1:]:
            if idx_status < len(row):
                val = row[idx_status].strip()
                if val and val not in seen:
                    seen.add(val)
                    options.append(val)

        return options

    async def mark_tasks_released(
        self,
        tasks: Sequence[Task],
        release_label: str,
    ) -> list[tuple[Task, DataSourceError]]:
        """Batch-write release_label into each task's 'Релиз' cell in Google Sheets."""
        if not tasks:
            return []

        ranges = await self._current_release_ranges(tasks)
        body = {
            "valueInputOption": "RAW",
            "data": [
                {
                    "range": ranges[idx],
                    "values": [[release_label]],
                }
                for idx in range(len(tasks))
            ],
        }
        try:
            await self._request(
                "POST",
                f"/spreadsheets/{self._spreadsheet_id}/values:batchUpdate",
                json_body=body,
            )
            return []
        except GoogleSheetsAPIError as exc:
            logger.error("Failed to batch-update Google Sheets 'Релиз' cells: %s", exc)
            return [(task, exc) for task in tasks]

    async def append_task(
        self,
        *,
        title: str,
        details: str,
        reporter: str,
        status: str,
        task_type: str,
        updated_at: str,
    ) -> str:
        """Append a new task row (used by /bug) and return its ID.

        The ID is the largest numeric ID in the sheet plus one. Optional columns (Описание, Источник,
        Обновлено, Тип) are filled when the sheet has them; otherwise details and reporter go into Задача.
        Values are written RAW, so player text can never become a formula.
        """
        sheet_title, rows = await self._read_all_rows()
        if not rows:
            raise GoogleSheetsAPIError(
                f"Лист «{sheet_title}» пустой: в первой строке должны быть заголовки колонок.",
                code="missing_columns",
            )
        header_map = _build_header_map(rows[0])
        self._require_headers(header_map, sheet_title)
        idx_title = header_map.get(COL_TITLE.casefold())
        if idx_title is None:
            raise GoogleSheetsAPIError(
                f"В первой строке листа «{sheet_title}» нет колонки «{COL_TITLE}».",
                code="missing_columns",
            )

        idx_id = header_map.get(COL_ID.casefold())
        next_number = 1
        if idx_id is not None:
            numbers = [
                int(row[idx_id].strip())
                for row in rows[1:]
                if idx_id < len(row) and row[idx_id].strip().isdigit()
            ]
            next_number = max(numbers, default=0) + 1
        new_id = str(next_number) if idx_id is not None else f"{ROW_ID_PREFIX}{len(rows) + 1}"

        cells: dict[int, str] = {}
        title_text = title.strip()
        extra: list[str] = []
        idx_description = header_map.get(COL_DESCRIPTION.casefold())
        idx_source = header_map.get(COL_SOURCE.casefold())
        if details.strip():
            if idx_description is not None:
                cells[idx_description] = details.strip()
            else:
                extra.append(details.strip())
        if idx_source is not None:
            cells[idx_source] = reporter
        else:
            extra.append(reporter)
        if extra:
            title_text = "\n".join([title_text, *extra])
        cells[idx_title] = title_text
        cells[header_map[COL_STATUS.casefold()]] = status
        if idx_id is not None:
            cells[idx_id] = new_id
        for column, value in ((COL_TYPE, task_type), (COL_UPDATED, updated_at)):
            idx = header_map.get(column.casefold())
            if idx is not None:
                cells[idx] = value

        row_values = [""] * (max(cells) + 1)
        for idx, value in cells.items():
            row_values[idx] = value

        encoded_range = quote(f"{_quote_sheet_title(sheet_title)}!A1", safe="")
        await self._request(
            "POST",
            f"/spreadsheets/{self._spreadsheet_id}/values/{encoded_range}:append",
            params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            json_body={"values": [row_values]},
            retry_network_errors=False,
        )
        logger.info("Appended task %s to Google Sheets tab %r.", new_id, sheet_title)
        return new_id

    async def _current_release_ranges(self, tasks: Sequence[Task]) -> list[str]:
        """Return the 'Релиз' cell for each task, re-located by its ID in case rows moved.

        Rows may be sorted or inserted between the preview and the publish click, so the row number
        captured at fetch time can be stale. Tasks with a unique ID are matched again by that ID;
        everything else (no ID, duplicate ID, read failure) falls back to the cell captured at fetch time.
        """
        fallback = [task.page_id for task in tasks]
        try:
            sheet_title, rows = await self._read_all_rows()
        except GoogleSheetsAPIError as exc:
            logger.warning("Could not re-read Google Sheet before writing 'Релиз', using cached rows: %s", exc)
            return fallback
        if not rows:
            return fallback

        header_map = _build_header_map(rows[0])
        idx_id = header_map.get(COL_ID.casefold())
        idx_release = header_map.get(COL_RELEASE.casefold())
        if idx_id is None or idx_release is None:
            return fallback

        row_by_id: dict[str, int] = {}
        duplicates: set[str] = set()
        for row_number, row in enumerate(rows[1:], start=2):
            raw_id = row[idx_id].strip() if idx_id < len(row) else ""
            if not raw_id:
                continue
            if raw_id in row_by_id:
                duplicates.add(raw_id)
            row_by_id[raw_id] = row_number

        quoted_sheet = _quote_sheet_title(sheet_title)
        release_col_letter = _col_index_to_letter(idx_release)
        result: list[str] = []
        for task in tasks:
            row_number = row_by_id.get(task.display_id)
            if row_number is None or task.display_id in duplicates:
                result.append(task.page_id)
                continue
            new_range = f"{quoted_sheet}!{release_col_letter}{row_number}"
            if new_range != task.page_id:
                logger.info(
                    "Task %s moved in Google Sheet: writing 'Релиз' to %s instead of %s.",
                    task.display_id,
                    new_range,
                    task.page_id,
                )
            result.append(new_range)
        return result


class SheetsClientFactory:
    """Creates and caches one GoogleSheetsClient per (spreadsheet, tab), sharing auth and HTTP pool."""

    def __init__(
        self,
        *,
        token_provider: Callable[[], Awaitable[str]],
        service_account_email: str = "",
        http_client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        self._token_provider = token_provider
        self.service_account_email = service_account_email
        self._owns_client = http_client is None
        self._http_client = http_client or httpx.AsyncClient(
            base_url=GOOGLE_SHEETS_API_BASE_URL,
            timeout=httpx.Timeout(timeout),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._clients: dict[tuple[str, str | None], GoogleSheetsClient] = {}

    @classmethod
    def from_service_account(
        cls,
        *,
        service_account_file: Path | None = None,
        service_account_json: str | None = None,
    ) -> SheetsClientFactory:
        auth = GoogleServiceAccountAuth(
            service_account_file=service_account_file,
            service_account_json=service_account_json,
        )
        return cls(token_provider=auth.get_token, service_account_email=auth.client_email)

    def client_for(self, spreadsheet_id: str, sheet_name: str | None = None) -> GoogleSheetsClient:
        key = (spreadsheet_id, sheet_name or None)
        client = self._clients.get(key)
        if client is None:
            client = GoogleSheetsClient(
                spreadsheet_id,
                sheet_name=sheet_name,
                http_client=self._http_client,
                token_provider=self._token_provider,
            )
            self._clients[key] = client
        return client

    async def aclose(self) -> None:
        self._clients.clear()
        if self._owns_client:
            await self._http_client.aclose()

"""Google Sheets integration for recording sales."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

import gspread

logger = logging.getLogger(__name__)

_client: gspread.Client | None = None
_spreadsheets: dict[str, gspread.Spreadsheet] = {}
_sheet_lock = threading.Lock()

INVOICE_ID_COLUMN = 8


def _get_client(credentials_path: str) -> gspread.Client:
    global _client
    if _client is None:
        _client = gspread.service_account(filename=credentials_path)
    return _client


def _get_worksheet(
    credentials_path: str,
    spreadsheet_id: str,
    sheet_id: int,
) -> gspread.Worksheet:
    book = _spreadsheets.get(spreadsheet_id)
    if book is None:
        client = _get_client(credentials_path)
        book = client.open_by_key(spreadsheet_id)
        _spreadsheets[spreadsheet_id] = book
    # gspread's value operations use A1 ranges built from the current title.
    return book.get_worksheet_by_id(sheet_id)


def _read_invoice_column(sheet: gspread.Worksheet) -> list[str]:
    if sheet.col_count < INVOICE_ID_COLUMN:
        sheet.add_cols(INVOICE_ID_COLUMN - sheet.col_count)
    invoice_cells = sheet.col_values(INVOICE_ID_COLUMN)
    if not invoice_cells or invoice_cells[0] != "Invoice ID":
        sheet.hide_columns(7, 8)
        sheet.update_acell("H1", "Invoice ID")
    return invoice_cells


def append_sale(
    credentials_path: str,
    spreadsheet_id: str,
    sheet_id: int,
    *,
    invoice_id: str,
    account: str,
    amount: float,
    user_name: str,
    date_time: datetime,
    cuid: str,
) -> bool:
    """Append a sale once, using the hidden Invoice ID column as the key.

    Returns ``True`` when a row was appended and ``False`` when it already
    existed. Exceptions are intentionally propagated so the durable delivery
    worker can record the failure and retry later.
    """
    with _sheet_lock:
        sheet = _get_worksheet(credentials_path, spreadsheet_id, sheet_id)
        if invoice_id in _read_invoice_column(sheet):
            logger.info("gsheet_sale_already_recorded invoice_id=%s", invoice_id)
            return False

        row = [
            account,
            amount,
            user_name,
            date_time.astimezone(timezone(timedelta(hours=3))).strftime(
                "%d.%m.%y %H:%M:%S"
            ),
            cuid,
            "",
            "",
            invoice_id,
        ]
        sheet.append_row(row, value_input_option="USER_ENTERED")
        logger.info(
            "gsheet_sale_recorded invoice_id=%s account=%s amount=%s cuid=%s",
            invoice_id,
            account,
            amount,
            cuid,
        )
        return True

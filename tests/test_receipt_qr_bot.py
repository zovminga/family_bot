"""Receipt by QR in Telegram and in Data: card title, warnings, the Receipt column (#90, #91)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from family_bot import bot, receipt_qr, undo
from family_bot.draft_expense import save_drafts
from family_bot.expense import ExpenseRecord, append_expense
from family_bot.sheet_data import parse_rows
from tests.conftest import FakeSheetsClient
from tests.test_draft_live_card import _media, run

HEADERS = ["Date", "Month", "Category", "Amount", "Currency", "Who", "Comment"]
NUMBER = "TESTREQ1-TESTSIG1-4242"
QR_ITEM = {"comment": "Bread", "amount": 1000.0, "category": "Food", "currency": "дин",
           "date": "12.12.2026", "receipt": NUMBER}


def qr_result(**extra: Any) -> dict:
    return {"expenses": [dict(QR_ITEM)], "merchant": "TEST SHOP", "note": "", "source": "qr",
            "receipt": NUMBER, "total": 1000.0, **extra}


def photo_card(monkeypatch: pytest.MonkeyPatch, result: dict,
               sheets: FakeSheetsClient | None = None) -> str:
    monkeypatch.setattr(bot.receipt_qr, "read_receipt", lambda *a, **kw: result)
    upd, msg, ctx = _media("photo")
    if sheets is not None:
        ctx.bot_data[bot.config.KEY].sheets = sheets
    run(bot.photo_handler(upd, ctx))
    return msg.bot.sent[-1].edits[-1][0]


def test_card_says_by_qr_and_shop(monkeypatch: pytest.MonkeyPatch) -> None:
    text = photo_card(monkeypatch, qr_result())
    assert text.startswith("📝") and "Чек · TEST SHOP — по QR" in text
    assert "уже внесён" not in text


def test_photo_fallback_says_by_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    result = {**qr_result(source="photo", receipt=""), "merchant": "Shop"}
    assert "Чек · Shop — по фото" in photo_card(monkeypatch, result)


def test_receipt_already_in_data_is_warned_but_can_be_saved(
        monkeypatch: pytest.MonkeyPatch) -> None:
    sheets = FakeSheetsClient(data_values=[
        [*HEADERS, "Чек"], ["12.12.2026", "2026-12", "Food", "1000", "дин", "Ann", "x", NUMBER]])
    text = photo_card(monkeypatch, qr_result(), sheets)
    assert "⚠️ Этот чек уже внесён 12.12.2026" in text


def test_not_a_sale_gets_text_and_no_card(monkeypatch: pytest.MonkeyPatch) -> None:
    text = photo_card(monkeypatch, qr_result(expenses=[], reply=receipt_qr.NOT_A_SALE))
    assert text == receipt_qr.NOT_A_SALE


def test_already_entered_checks_only_qr_numbers() -> None:
    rows = parse_rows([*HEADERS, "Receipt"],
                      [["01.12.2026", "", "Food", "5", "дин", "Ann", "", NUMBER],
                       ["02.12.2026", "", "Food", "5", "дин", "Ann", "", ""]])
    assert receipt_qr.already_entered(rows, NUMBER) == "⚠️ Этот чек уже внесён 01.12.2026"
    assert receipt_qr.already_entered(rows, "OTHER-1-2") == ""
    assert receipt_qr.already_entered(rows, "") == ""


# ---------- the Receipt column ----------

def test_saving_a_qr_draft_adds_the_receipt_column_once() -> None:
    sheets = FakeSheetsClient(data_values=[HEADERS])
    save_drafts(sheets, [{**QR_ITEM, "who": "Ann"}, {**QR_ITEM, "who": "Ann", "comment": "Soap"}])
    assert sheets.read_data_headers() == [*HEADERS, "Receipt"]
    rows = parse_rows(sheets.read_data_values()[0], sheets.read_data_values()[1:])
    assert [r.receipt for r in rows] == [NUMBER, NUMBER]


def test_draft_without_receipt_keeps_the_sheet_layout() -> None:
    sheets = FakeSheetsClient(data_values=[HEADERS])
    save_drafts(sheets, [{**QR_ITEM, "who": "Ann", "receipt": ""}])
    assert sheets.read_data_headers() == HEADERS


def test_large_and_receipt_together_add_both_columns() -> None:
    sheets = FakeSheetsClient(data_values=[HEADERS])
    append_expense(sheets, ExpenseRecord(date="12.12.2026", category="Food", amount=5,
                                         currency="дин", who="Ann", large=True, receipt=NUMBER))
    assert sheets.read_data_headers() == [*HEADERS, "Large", "Receipt"]


def test_russian_receipt_header_is_used_and_old_sheet_reads_empty() -> None:
    sheets = FakeSheetsClient(data_values=[[*HEADERS, "Чек"]])
    append_expense(sheets, ExpenseRecord(date="12.12.2026", category="Food", amount=5,
                                         currency="дин", who="Ann", receipt=NUMBER))
    assert sheets.read_data_headers() == [*HEADERS, "Чек"]
    assert sheets.appended_rows[-1][-1] == NUMBER
    assert parse_rows(HEADERS, [["12.12.2026", "", "Food", "5", "дин", "Ann", ""]])[0].receipt == ""


def test_undo_ignores_the_receipt_column() -> None:
    sheets = FakeSheetsClient(data_values=[[*HEADERS, "Receipt"]])
    record = ExpenseRecord(date="12.12.2026", category="Food", amount=5, currency="дин",
                           who="Ann", receipt=NUMBER)
    append_expense(sheets, record)
    sheets._data_values[-1][-1] = "edited by hand"
    user_data: dict = {}
    now = datetime(2026, 12, 12, 18)
    [[(_, data, _)]] = undo.remember(user_data, [record], now)
    assert undo.undo(user_data, data, sheets, now).done

"""Card payment in Telegram: a parsed bank notification → a Draft card in the person's chat.

``web.CardPaymentHandler`` calls ``handle`` in a task. Parsing lives in
``card_payment``; this module reads Data, sends the card and registers the
Draft in that person's ``user_data``, so the usual Draft buttons work on it.
The private chat with the bot has the person's Telegram id as its id.
"""
from __future__ import annotations

import asyncio
from typing import Callable

from telegram.ext import Application

from family_bot import auth
from family_bot import card_payment as cp
from family_bot import category_memory
from family_bot import clock
from family_bot import config
from family_bot import draft_expense as draft
from family_bot import errors
from family_bot import fx
from family_bot import large_expense
from family_bot import navigation as nav
from family_bot import text_input
from family_bot.currency import format_amount
from family_bot.sheet_data import DATE_FMT, Row
from family_bot.sheets import SheetsClient

# bot_data key: recent charges for ``card_payment.is_repeat``.
KEY_SEEN = "card_payments_seen"

# Reads Data rows; blocking, called in a thread.
LoadRows = Callable[[SheetsClient], list[Row]]


def _same_note(row: Row) -> str:
    return cp.SAME_IN_DATA.format(
        date=row.date.strftime(DATE_FMT) if row.date else "?",
        amount=format_amount(row.amount, row.currency), comment=row.comment or "—")


async def handle(application: Application, user_id: int, text: str,
                 load_rows: LoadRows) -> None:
    """
    Turn one bank notification into a Draft card, or do nothing.

    Nothing is sent for a text without digits, a non-charge, a second report
    of the same charge, or when Sheets is not set up. Failures are logged
    without the text and the bot keeps running.

    Parameters
    ----------
    application : Application
        The running bot.
    user_id : int
        Telegram id of the key's owner (an allowlisted person).
    text : str
        Notification title and body.
    load_rows : LoadRows
        Reads Data rows for Category hints and the same-amount warning.
    """
    settings: config.Config = application.bot_data[config.KEY]
    if settings.sheets is None or not text_input.looks_like_expense(text):
        return
    try:
        rows = await asyncio.to_thread(load_rows, settings.sheets)
        corrections = await asyncio.to_thread(
            category_memory.read_corrections, settings.sheets)
        charge = await asyncio.to_thread(lambda: cp.read_charge(
            text, categories=settings.categories, currencies=settings.currencies,
            default_currency=settings.default_currency,
            hints=category_memory.Memory(rows, corrections, settings.categories).hints([text])))
    except Exception as e:  # noqa: BLE001 - a failed notification must not stop the bot
        errors.log_exception("Card payment", e)
        return
    if charge is None:
        return
    now = clock.now()
    seen = application.bot_data.setdefault(KEY_SEEN, [])
    if cp.is_repeat(seen, user_id, charge, now):
        return
    item = cp.draft_item(charge, today=now.strftime(DATE_FMT))
    item["who"] = auth.spender_name(user_id, str(user_id), settings.allowed_users)
    same = cp.same_in_data(rows, charge, now.date())
    session = draft.DraftSession(items=[item], transcript=cp.SOURCE, merchant=charge.merchant,
                                 note=_same_note(same) if same else "")

    def is_large(amount: float, currency: str) -> bool:
        return large_expense.suggest(
            amount, currency, threshold=settings.large_threshold,
            threshold_currency=settings.large_threshold_currency, get_rate=fx.rate)

    try:
        # Rates may be read from the network: keep the event loop free.
        await asyncio.to_thread(draft.mark_large, session, is_large)
        draft.add_draft(application.user_data[user_id], session)
        await application.bot.send_message(
            user_id, draft.card_text(session),
            reply_markup=nav.inline_markup(draft.main_buttons(session)))
    except Exception as e:  # noqa: BLE001 - a failed card must not stop the bot
        errors.log_exception("Card payment card", e)
        # No card was sent: let the second notification of this charge try again.
        seen.remove((user_id, charge.amount, charge.currency, now))

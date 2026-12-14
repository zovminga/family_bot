"""Card payment: a bank app's notification text → one Draft item (no Telegram).

An iOS Shortcuts automation sends the text of the bank's notification to the
bot. Claude reads it: is it a charge, amount, Currency, merchant, Category.
The text itself holds the card digits and the balance, so it is never stored,
logged or shown: only the parsed fields leave this module.

One charge often comes as two notifications (Raiffeisen sends two), so
``is_repeat`` merges reports of the same amount from one person within
``REPEAT_WINDOW``. Telegram side: ``card_payment_bot``.
"""
from __future__ import annotations

import os
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Optional

from family_bot import llm
from family_bot import voice_input
from family_bot.sheet_data import Row

# Two reports of one charge arrive seconds apart; two real charges of the same
# amount within this window are rare and merge too.
REPEAT_WINDOW = timedelta(minutes=10)
# A past comment shorter than this is too likely to occur in any notification by chance.
MIN_MERCHANT_LEN = 3
# Past comments found in the notification that go into the prompt as examples.
MAX_EXAMPLES = 5
# The JSON reply is one short object.
MAX_TOKENS = 256
# Shown on the card when Data already has the same amount on the same day.
SAME_IN_DATA = "⚠️ Похожая трата уже есть в таблице: {date} — {amount} — {comment}"
# Draft source line on the card (the notification text is never shown).
SOURCE = "💳 Оплата картой"


@dataclass(frozen=True)
class Charge:
    """A charge read from a notification: the fields of one Draft item."""

    amount: float
    currency: str
    merchant: str
    category: str


def past_categories(rows: list[Row], text: str) -> list[tuple[str, str]]:
    """
    Past comments that occur in the notification, each with its usual Category.

    Parameters
    ----------
    rows : list[Row]
        Data rows.
    text : str
        Notification text.

    Returns
    -------
    list[tuple[str, str]]
        (comment, most frequent Category for it), most used comments first,
        at most ``MAX_EXAMPLES``.
    """
    low = text.casefold()
    spelling: dict[str, str] = {}  # casefolded comment -> first spelling seen
    seen: dict[str, Counter] = {}
    for r in rows:
        comment = r.comment.strip()
        key = comment.casefold()
        if len(comment) >= MIN_MERCHANT_LEN and key in low:
            spelling.setdefault(key, comment)
            seen.setdefault(key, Counter())[r.category] += 1
    ranked = sorted(seen.items(), key=lambda kv: -sum(kv[1].values()))
    return [(spelling[k], counts.most_common(1)[0][0]) for k, counts in ranked[:MAX_EXAMPLES]]


def _prompt(text: str, categories: list[str], currencies: list[str],
            default_currency: str, examples: list[tuple[str, str]]) -> str:
    cats = "\n".join(f"- {c}" for c in categories)
    past = "".join(f"- «{c}» → категория «{cat}»\n" for c, cat in examples)
    past_block = ("Так эта семья раньше записывала траты у похожих продавцов:\n"
                  f"{past}\n") if past else ""
    return (
        "Ты разбираешь текст уведомления банковского приложения (часто на сербском). "
        "Верни СТРОГО JSON.\n\n"
        "Реши, списание ли это с карты (оплата покупки или услуги). Не списание: "
        "реклама, поступление денег, перевод себе, код подтверждения, отказ в оплате.\n\n"
        f"Допустимые КАТЕГОРИИ (ровно одна):\n{cats}\n\n"
        f"Допустимые ВАЛЮТЫ: {', '.join(currencies)}. RSD — это «дин». "
        f"Если валюта не видна — {default_currency}.\n\n"
        + voice_input._merchant_hints_block() + past_block +
        "Правила:\n"
        "- amount: сумма списания числом. «4.700,00» и «4700.00» — это 4700. "
        "Остаток на счёте (Raspoloživo, raspolozivo) — НЕ сумма.\n"
        "- merchant: короткое человеческое имя продавца без города, страны и "
        "номеров («MAXI 0123 BEOGRAD» → «Maxi», «FITPASS ONLINE BEOGRAD RS» → «Fitpass»).\n"
        "- category: строго одна из списка, по продавцу. Если ничего не подходит — 'Other'.\n\n"
        "Формат ответа (без markdown):\n"
        '{"charge":true,"amount":123.45,"currency":"дин","merchant":"...","category":"..."}\n'
        'или {"charge":false}\n\n'
        f"Уведомление: {text}"
    )


def read_charge(text: str, *, categories: list[str], currencies: list[str],
                default_currency: str, examples: list[tuple[str, str]],
                model: str = voice_input.DEFAULT_LLM_MODEL) -> Optional[Charge]:
    """
    Ask Claude whether the notification is a charge and read its fields.

    Parameters
    ----------
    text : str
        Notification title and body.
    categories, currencies : list[str]
        Allowed values the answer is snapped to.
    default_currency : str
        Currency when the text names none Claude can match.
    examples : list[tuple[str, str]]
        ``past_categories`` result.
    model : str
        Claude model id.

    Returns
    -------
    Optional[Charge]
        None when it is not a charge or has no amount above zero.

    Raises
    ------
    RuntimeError
        ANTHROPIC_API_KEY is not set.
    """
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY is not set — cannot read the card payment.")
    resp = llm.client().messages.create(
        model=model, max_tokens=MAX_TOKENS,
        messages=[{"role": "user", "content": _prompt(
            text, categories, currencies, default_currency, examples)}])
    parsed = llm.extract_json_object(llm.reply_text(resp))
    if parsed.get("charge") is not True:
        return None
    amount = voice_input._snap_amount(parsed.get("amount"))
    if amount is None:
        return None
    return Charge(
        amount=amount,
        currency=voice_input._snap_currency(parsed.get("currency"), currencies,
                                            default_currency),
        merchant=str(parsed.get("merchant") or "").strip(),
        category=voice_input._snap_category(parsed.get("category"), categories))


def is_repeat(seen: list[tuple[int, float, str, datetime]], user_id: int,
              charge: Charge, now: datetime) -> bool:
    """
    True when this person reported the same amount and Currency within ``REPEAT_WINDOW``.

    A new charge is remembered in ``seen``; entries older than the window are dropped.

    Parameters
    ----------
    seen : list
        (user id, amount, Currency, time) of recent charges; changed in place.
    user_id : int
        Telegram id of the person whose phone sent the notification.
    charge : Charge
        The charge just read.
    now : datetime
        Current time.

    Returns
    -------
    bool
        True for a second report of a remembered charge.
    """
    seen[:] = [s for s in seen if now - s[3] < REPEAT_WINDOW]
    for uid, amount, cur, _ in seen:
        if uid == user_id and amount == charge.amount and cur == charge.currency:
            return True
    seen.append((user_id, charge.amount, charge.currency, now))
    return False


def same_in_data(rows: list[Row], charge: Charge, day: date) -> Optional[Row]:
    """The first Data row with the same amount and Currency on ``day``, if any."""
    for r in rows:
        if r.date == day and r.amount == charge.amount and r.currency == charge.currency:
            return r
    return None


def draft_item(charge: Charge, *, today: str) -> dict:
    """A Draft item: the merchant as comment, dated today."""
    return {"comment": charge.merchant, "amount": charge.amount,
            "currency": charge.currency, "date": today, "category": charge.category}

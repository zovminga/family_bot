"""Draft card «✏️ Сумма» / «👤 Кто» wiring in the bot (issue #31)."""
from __future__ import annotations

import asyncio

import pytest
from telegram.ext import ApplicationHandlerStop

from family_bot import bot, draft_expense as draft
from family_bot import navigation as nav
from tests.conftest import FakeSheetsClient, bot_context
from tests.known_bugs.fakes import FakeQuery, make_update


def run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture
def ctx():
    return bot_context(sheets=FakeSheetsClient(), currencies=["дин", "€"],
                       allowed_users={111: "Azat", 222: "Lisa"})


def _open_draft(ctx):
    return draft.add_draft(ctx.user_data, draft.DraftSession(items=[{
        "date": "19.11.2026", "category": "Food", "amount": 350.0, "currency": "дин",
        "who": "Azat", "comment": "кофе"}]))


def _tap(ctx, session, payload):
    query = FakeQuery(f"vx:{session.id}:{payload}")
    run(bot.vx_callback(make_update(query=query), ctx))
    return query


def _card(query, n=0):
    """Text and reply_markup of the n-th edit of the tapped card (edit steps edit the card)."""
    text, kw = query.message.edits[n]
    return text, kw.get("reply_markup")


def test_typed_amount_updates_the_card(ctx):
    session = _open_draft(ctx)
    query = _tap(ctx, session, "amt:0")
    assert "Введи новую сумму" in _card(query)[0]
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(make_update("1 200 €"), ctx))
    assert (session.items[0]["amount"], session.items[0]["currency"]) == (1200.0, "€")
    card, kw = query.message.edits[-1]
    assert "1 200 €" in card
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data


def test_bad_amount_is_asked_again(ctx):
    session = _open_draft(ctx)
    query = _tap(ctx, session, "amt:0")
    upd = make_update("0")
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(upd, ctx))
    text, _ = _card(query, -1)
    assert "больше нуля" in text and "Введи новую сумму" in text
    assert upd.message.replies == []
    assert session.items[0]["amount"] == 350.0
    assert bot.KEY_AMOUNT_EDIT in ctx.user_data


def test_text_without_pending_edit_passes_through(ctx):
    _open_draft(ctx)
    assert run(bot.draft_amount_text(make_update("кофе 350"), ctx)) is None


def test_home_button_drops_pending_edit_and_passes_through(ctx):
    session = _open_draft(ctx)
    _tap(ctx, session, "amt:0")
    assert run(bot.draft_amount_text(make_update(nav.HOME_BUTTON), ctx)) is None
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data


@pytest.mark.parametrize("text", [nav.ADD_EXPENSE, "/start", "кофе"])
def test_menu_button_command_or_word_drops_pending_edit(ctx, text):
    session = _open_draft(ctx)
    _tap(ctx, session, "amt:0")
    assert run(bot.draft_amount_text(make_update(text), ctx)) is None
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data


def test_other_card_button_drops_pending_edit(ctx):
    session = _open_draft(ctx)
    _tap(ctx, session, "amt:0")
    _tap(ctx, session, "menu")
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data


def test_pending_edit_on_saved_draft_passes_through(ctx):
    session = _open_draft(ctx)
    _tap(ctx, session, "amt:0")
    session.closed = True
    assert run(bot.draft_amount_text(make_update("500"), ctx)) is None
    assert session.items[0]["amount"] == 350.0


def test_who_button_lists_allowlist_spenders(ctx):
    session = _open_draft(ctx)
    query = _tap(ctx, session, "who:0")
    _, markup = _card(query)
    labels = [b.text for row in markup.inline_keyboard for b in row]
    assert labels == ["Azat", "Lisa", "⬅️ Назад"]
    _tap(ctx, session, "setwho:0:1")
    assert session.items[0]["who"] == "Lisa"


def test_amount_edit_runs_after_allowlist_and_before_conversation():
    app = bot.build_application("123:abc")
    groups = app.handlers
    assert bot.EDITED_MESSAGES in groups[min(groups)]
    allowlist = next(g for g, hs in groups.items()
                     if any(getattr(h, "callback", None) is bot.enforce_allowlist for h in hs))
    amount = next(g for g, hs in groups.items()
                  if any(getattr(h, "callback", None) is bot.draft_amount_text for h in hs))
    assert min(groups) < allowlist < amount < 0


# --- «💱 Валюта»: Recent currencies, «🌍 Другая», search (issue #33) ---

def _labels(markup):
    return {b.text: b.callback_data for row in markup.inline_keyboard for b in row}


def test_currency_button_shows_recent_currencies_of_this_user(ctx):
    from tests.conftest import settings_of

    settings_of(ctx).sheets.users[111] = ["CNY", "дин", "€"]
    session = _open_draft(ctx)
    query = _tap(ctx, session, "cur:0")
    text, markup = _card(query)
    assert "введи код" in text
    rows = [[b.text for b in row] for row in markup.inline_keyboard]
    assert rows == [["🇨🇳 CNY", "🇷🇸 дин", "🇪🇺 €"], ["🌍 Другая"], ["⬅️ Назад"]]


def test_typed_currency_on_recent_step_sets_it(ctx):
    session = _open_draft(ctx)
    _tap(ctx, session, "cur:0")
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(make_update("лари"), ctx))
    assert session.items[0]["currency"] == "GEL"


def test_other_page_then_pick_sets_iso_code_and_recent(ctx):
    from tests.conftest import settings_of

    session = _open_draft(ctx)
    query = _tap(ctx, session, "cur:0:page:0")
    text, markup = _card(query)
    assert "Все валюты" in text
    pick = _labels(markup)["🇬🇪 GEL"]
    query = _tap(ctx, session, pick.split(":", 2)[2])
    assert session.items[0]["currency"] == "GEL"
    assert "350 GEL" in _card(query)[0]
    assert settings_of(ctx).sheets.users[111] == ["GEL", "дин", "€"]


@pytest.mark.parametrize("text, stored", [("юань", "CNY"), ("GEL", "GEL"), ("фунт", "£")])
def test_typed_currency_after_other_sets_it(ctx, text, stored):
    from tests.conftest import settings_of

    session = _open_draft(ctx)
    query = _tap(ctx, session, "cur:0:page:0")
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(make_update(text), ctx))
    assert session.items[0]["currency"] == stored
    card, _ = query.message.edits[-1]
    assert f"350 {stored}" in card
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data
    assert settings_of(ctx).sheets.users[111][0] == stored


def test_typed_unknown_currency_is_asked_again(ctx):
    session = _open_draft(ctx)
    query = _tap(ctx, session, "cur:0:page:0")
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(make_update("тугрик"), ctx))
    assert session.items[0]["currency"] == "дин"
    assert "Не нашёл" in query.message.edits[-1][0]
    assert bot.KEY_AMOUNT_EDIT in ctx.user_data


@pytest.mark.parametrize("text", [nav.ADD_EXPENSE, nav.HOME_BUTTON, "/start", "кофе 350"])
def test_menu_command_or_expense_text_ends_currency_wait(ctx, text):
    session = _open_draft(ctx)
    _tap(ctx, session, "cur:0:page:0")
    assert run(bot.draft_amount_text(make_update(text), ctx)) is None
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data
    assert session.items[0]["currency"] == "дин"


# --- 💬 Комментарий ---

def _labels_of(grid):
    return {label: cb for row in grid for label, cb, *_ in row}


def test_comment_button_on_single_card_and_item_menu(ctx):
    session = _open_draft(ctx)
    assert _labels_of(draft.main_buttons(session))["💬 Комментарий"] == f"vx:{session.id}:com:0"
    two = draft.add_draft(ctx.user_data, draft.DraftSession(items=[
        dict(session.items[0]), dict(session.items[0])]))
    assert _labels_of(draft.item_edit_buttons(two, 1))["💬 Комментарий"] == f"vx:{two.id}:com:1"


def test_typed_comment_updates_the_card(ctx):
    session = _open_draft(ctx)
    query = _tap(ctx, session, "com:0")
    assert "Напиши новый комментарий" in _card(query)[0]
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(make_update("  латте   на вынос "), ctx))
    assert session.items[0]["comment"] == "латте на вынос"
    assert "латте на вынос" in query.message.edits[-1][0]
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data


def test_dash_clears_the_comment_and_long_text_is_cut(ctx):
    session = _open_draft(ctx)
    _tap(ctx, session, "com:0")
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_amount_text(make_update("-"), ctx))
    assert session.items[0]["comment"] == ""
    draft.set_comment(session, 0, "x" * 500)
    assert len(session.items[0]["comment"]) == draft.MAX_COMMENT_LEN


def test_command_or_menu_button_ends_the_comment_wait(ctx):
    session = _open_draft(ctx)
    for text in ("/start", nav.SHOW_STATS):
        _tap(ctx, session, "com:0")
        run(bot.draft_amount_text(make_update(text), ctx))  # passes on, no stop
        assert session.items[0]["comment"] == "кофе"
        assert bot.KEY_AMOUNT_EDIT not in ctx.user_data

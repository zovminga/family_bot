"""Voice as the comment: the manual comment step and «💬 Комментарий» on a Draft card."""
from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from telegram import Chat, Message, Update, User, Voice
from telegram.error import TimedOut
from telegram.ext import ApplicationHandlerStop, ConversationHandler

from family_bot import bot, live_card
from family_bot import draft_expense as draft
from family_bot.conversation_states import State
from family_bot.flows import manual
from tests.conftest import FakeSheetsClient, bot_context
from tests.known_bugs.fakes import FakeBot, FakeMessage, FakeQuery, make_update


def run(coro):
    # Not asyncio.run: it unsets the current loop that other tests get.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _File:
    async def download_as_bytearray(self) -> bytearray:
        return bytearray(b"ogg")


class VoiceBot(FakeBot):
    async def get_file(self, file_id: str) -> _File:
        return _File()


@pytest.fixture
def ctx():
    context = bot_context(sheets=FakeSheetsClient(), currencies=["дин", "€"],
                          allowed_users={111: "Azat"})
    context.bot = VoiceBot()
    return context


def voice_update(ctx):
    upd = make_update(bot=ctx.bot)
    upd.message.voice, upd.message.audio = SimpleNamespace(file_id="v1"), None
    return upd


def hears(monkeypatch, result):
    def transcribe(data: bytes) -> str:
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(bot.vx, "transcribe", transcribe)


def no_claude(*args, **kwargs):
    raise AssertionError("a comment must not go to expense extraction")


def manual_card(ctx):
    card = FakeMessage("card", bot=ctx.bot, from_bot=True)
    ctx.user_data.update({"amt": 350.0, "cur": "дин", "cat": "Food", "spender": "Azat",
                          live_card.KEY_CARD: card})
    return card


def open_draft(ctx, n=1):
    session = draft.add_draft(ctx.user_data, draft.DraftSession(items=[{
        "date": "19.11.2026", "category": "Food", "amount": 350.0, "currency": "дин",
        "who": "Azat", "comment": "кофе"} for _ in range(n)]))
    card = FakeMessage("card", bot=ctx.bot, from_bot=True)
    return session, card


def tap_comment(ctx, session, card, i=0):
    query = FakeQuery(f"vx:{session.id}:com:{i}", message=card)
    run(bot.vx_callback(make_update(query=query), ctx))


# --- Manual input ---

def test_voice_on_manual_comment_step_goes_to_the_date(ctx, monkeypatch):
    hears(monkeypatch, "кофе с лизой")
    card, upd = manual_card(ctx), voice_update(ctx)
    assert run(bot.MANUAL.say_comment(upd, ctx)) == State.CHOOSE_DT
    assert ctx.user_data["comment"] == "кофе с лизой"
    assert "Комментарий: <b>кофе с лизой</b>" in card.edits[-1][0]
    assert manual.ASK_DATE in card.edits[-1][0]
    assert upd.message.deleted


@pytest.mark.parametrize("heard, reason", [
    ("", "Не расслышал"), (RuntimeError("vosk"), bot.NO_COMMENT_HEARD)])
def test_unclear_voice_keeps_the_manual_comment_step(ctx, monkeypatch, heard, reason):
    hears(monkeypatch, heard)
    card = manual_card(ctx)
    assert run(bot.MANUAL.say_comment(voice_update(ctx), ctx)) == State.TYPING_CMNT
    assert "comment" not in ctx.user_data
    assert reason in card.edits[-1][0] and manual.ASK_COMMENT in card.edits[-1][0]


# --- Draft card ---

def test_voice_replaces_the_comment_of_the_tapped_item(ctx, monkeypatch):
    hears(monkeypatch, "латте на вынос")
    monkeypatch.setattr(bot.vx, "extract_expenses", no_claude)
    session, card = open_draft(ctx, n=2)
    tap_comment(ctx, session, card, i=1)
    upd = voice_update(ctx)
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_comment_voice(upd, ctx))
    assert [it["comment"] for it in session.items] == ["кофе", "латте на вынос"]
    assert "латте на вынос" in card.edits[-1][0]
    assert upd.message.deleted and bot.KEY_AMOUNT_EDIT not in ctx.user_data


def test_unclear_voice_keeps_the_draft_comment_and_the_wait(ctx, monkeypatch):
    hears(monkeypatch, "")
    session, card = open_draft(ctx)
    tap_comment(ctx, session, card)
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_comment_voice(voice_update(ctx), ctx))
    assert session.items[0]["comment"] == "кофе"
    assert "Не расслышал" in card.edits[-1][0] and "Напиши новый" in card.edits[-1][0]
    assert ctx.user_data[bot.KEY_AMOUNT_EDIT].comment


def test_voice_without_a_comment_wait_is_still_a_new_expense(ctx):
    session, card = open_draft(ctx)
    assert run(bot.draft_comment_voice(voice_update(ctx), ctx)) is None
    run(bot.vx_callback(make_update(
        query=FakeQuery(f"vx:{session.id}:amt:0", message=card)), ctx))
    assert run(bot.draft_comment_voice(voice_update(ctx), ctx)) is None
    tap_comment(ctx, session, card)
    session.closed = True
    assert run(bot.draft_comment_voice(voice_update(ctx), ctx)) is None


def test_telegram_failure_does_not_pass_the_voice_on(ctx, monkeypatch):
    hears(monkeypatch, "подарок 500")
    session, card = open_draft(ctx)
    tap_comment(ctx, session, card)

    async def broken(text, **kw):
        raise TimedOut()
    card.edit_text = broken
    upd = voice_update(ctx)
    with pytest.raises(ApplicationHandlerStop):
        run(bot.draft_comment_voice(upd, ctx))
    assert upd.message.replies[0][0] == bot.CARD_NOT_UPDATED


def test_manual_comment_step_ends_a_draft_comment_wait(ctx):
    session, card = open_draft(ctx)
    tap_comment(ctx, session, card)
    manual_card(ctx)
    run(bot.MANUAL._ask_comment(voice_update(ctx), ctx))
    assert bot.KEY_AMOUNT_EDIT not in ctx.user_data


# --- Wiring ---

@pytest.mark.parametrize("state, in_flow", [
    (State.TYPING_CMNT, True), (State.TYPING_AMT, False), (State.CHOOSE_ACTION, False),
    (None, False)])
def test_only_the_comment_step_takes_a_voice_from_voice_handler(state, in_flow):
    app = bot.build_application("123:abc")
    conv = next(h for h in app.handlers[0] if isinstance(h, ConversationHandler))
    if state is not None:
        conv._conversations[(111, 111)] = state
    upd = Update(1, message=Message(
        message_id=1, date=datetime(2026, 11, 19), chat=Chat(id=111, type="private"),
        from_user=User(id=111, first_name="A", is_bot=False),
        voice=Voice(file_id="v", file_unique_id="v", duration=1)))
    first = next(h for h in app.handlers[0]
                 if h.check_update(upd) not in (None, False))
    assert (first is conv) == in_flow
    if not in_flow:
        assert first.callback is bot.voice_handler
    assert bot.DRAFT_COMMENT_VOICE in app.handlers[-1]

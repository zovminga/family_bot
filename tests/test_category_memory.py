"""Category hints from past Expenses and Corrections, and how Corrections are kept."""
from __future__ import annotations

import asyncio
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from telegram.error import TimedOut

from family_bot import bot
from family_bot import category_memory as cm
from family_bot import draft_expense as draft
from family_bot import card_payment_bot, llm, photo_input, receipt_qr, voice_input
from family_bot.sheet_data import Row
from family_bot.sheets import CORRECTIONS_HEADERS, GspreadSheetsClient
from tests.conftest import FakeSheetsClient, bot_context
from tests.known_bugs.fakes import FakeBot, FakeQuery, make_update

CATS = ["Food", "Transport", "Sport", "Household", "Other"]


def run(coro: Any) -> Any:
    # Not asyncio.run: it unsets the current loop that other tests get.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def row(category: str, comment: str) -> Row:
    return Row(date=date(2026, 12, 1), month="2026-12", category=category, amount=100.0,
               currency="дин", who="Azat", comment=comment)


def fix(comment: str, chosen: str, proposed: str = "Other") -> cm.Correction:
    return cm.Correction("01.12.2026", comment, "", proposed, chosen)


def similar(memory: cm.Memory, text: str) -> list[tuple[str, str]]:
    return [(p.text, p.category) for p in memory._similar(memory.history, [text])]


def line(text: str, category: str) -> str:
    return f"- «{text}» → категория «{category}»\n"


# ---------- search ----------

@pytest.mark.parametrize("past, new", [
    ("Maxi", "макси две тысячи динаров"),        # Latin in the sheet, Cyrillic from speech
    ("хлеб", "HLEB BELI 500G"),                  # Serbian receipt
    ("сыр", "СИР"),                              # Serbian Cyrillic
    ("шампуни", "шампунь 300"),                  # word ending
    ("Yandex Go", "Karticom 5574****2222, iznos: 672.00 RSD, Yandex Go Belgrade"),
    ("кофе с Лизой в центре города", "кофе 350"),  # a long past comment
    ("мёд", "мед 500"), ("DM", "дм 500"), ("H&M", "H&M BEOGRAD 4000 RSD"),
], ids=["latin", "receipt", "serbian", "ending", "notification", "long", "yo", "dm", "hm"])
def test_similar_text_is_found(past: str, new: str) -> None:
    assert similar(cm.Memory([row("Food", past)], [], CATS), new) == [(past, "Food")]


@pytest.mark.parametrize("past, new", [
    ("чай", "такси 500"), ("100 евро маме", "кофе 5 евро"), ("DM", "admin 500"), ("", "кофе"),
    ("350", "350"), ("евро", "кофе 5 евро"),
])
def test_unrelated_text_currency_and_numbers_do_not_match(past: str, new: str) -> None:
    assert similar(cm.Memory([row("Food", past)], [], CATS), new) == []


def test_most_frequent_category_wins_and_a_tie_goes_to_the_newer() -> None:
    often = cm.Memory([row("Food", "кофе"), row("Food", "Кофе"), row("Other", "кофе")], [], CATS)
    assert [(p.text, p.category, p.count) for p in often.history] == [("кофе", "Food", 3)]
    tie = cm.Memory([row("Food", "кофе"), row("Other", "кофе")], [], CATS)
    assert tie.history[0].category == "Other"


def test_receipt_comment_is_split_into_items() -> None:
    memory = cm.Memory([row("Food", "Doritos ×2, Pringles")], [], CATS)
    assert {p.text for p in memory.history} == {"Doritos", "Pringles"}


def test_category_gone_from_config_is_not_suggested() -> None:
    memory = cm.Memory([row("Old", "кофе"), row("Food", "чай")],
                       [fix("чай", "Food"), fix("чай", "Old")], CATS)
    assert memory.history == [] and [p.category for p in memory.corrections] == ["Food"]


# ---------- corrections over history ----------

def test_correction_outranks_any_amount_of_history_in_any_spelling() -> None:
    memory = cm.Memory([row("Food", "Maxi")] * 10, [fix("макси", "Household")], CATS)
    hints = memory.hints(["макси 500"])
    assert line("макси", "Household") in hints and "«Food»" not in hints


def test_correction_with_a_comma_or_yo_replaces_history() -> None:
    memory = cm.Memory([row("Food", "Sapun, tecni"), row("Food", "мёд")],
                       [fix("Sapun, tecni", "Household"), fix("мед", "Other")], CATS)
    assert memory.history == []


def test_every_expense_of_a_long_phrase_gets_its_hint() -> None:
    rows = [row("Food", c) for c in ("хлеб", "молоко", "кофе", "хлеб молоко", "кофе с молоком")]
    rows += [row("Food", f"частое слово{n}") for n in range(40) for _ in range(3)]
    memory = cm.Memory([*rows, row("Household", "шампунь")], [], CATS)
    hints = memory.hints(["кофе триста хлеб сто молоко двести шампунь пятьсот"])
    assert line("шампунь", "Household") in hints


@pytest.mark.parametrize("as_corrections", [False, True])
def test_every_item_of_a_long_receipt_gets_its_hint(as_corrections: bool) -> None:
    goods = ["Sapun", "Hleb", "Mleko", "Jogurt", "Piletina", "Banane", "Krompir", "Cokolada",
             "Testenina", "Paradajz", "Krastavac", "Kafa", "Ulje", "Deterdzent", "Salvete",
             "Sampon"]
    kinds = ["obican", "veliki", "mali", "domaci", "crveni", "plavi"]
    texts = [f"{g} {k}" for g in goods for k in kinds]
    memory = (cm.Memory([], [fix(t, "Food") for t in texts], CATS) if as_corrections
              else cm.Memory([row("Food", t) for t in texts], [], CATS))
    hints = memory.hints([f"{g} plavi" for g in goods])
    assert [g for g in goods if line(f"{g} plavi", "Food") not in hints] == []


def test_last_correction_for_a_text_wins() -> None:
    memory = cm.Memory([], [fix("кофе", "Food"), fix("Кофе", "Other")], CATS)
    assert [(p.text, p.category) for p in memory.corrections] == [("Кофе", "Other")]


def test_matching_correction_is_kept_when_there_are_too_many() -> None:
    old = fix("абонемент", "Sport")
    newer = [fix(f"слово {n}", "Food") for n in range(cm.MAX_CORRECTIONS + 20)]
    hints = cm.Memory([], [old, *newer], CATS).hints(["абонемент 4700"])
    assert line("абонемент", "Sport") in hints
    assert hints.count("→") == cm.MAX_CORRECTIONS


def test_prompt_size_is_bounded_and_texts_are_one_short_line() -> None:
    rows = [row("Food", f"товар {n}\n" + "x" * 500) for n in range(3000)]
    hints = cm.Memory(rows, [], CATS).hints([f"товар {n}" for n in range(200)])
    assert hints.count("→") <= cm.MAX_SIMILAR + cm.MAX_COMMON
    assert max(map(len, hints.splitlines())) < 400


def test_no_memory_no_block() -> None:
    assert cm.Memory().hints(["кофе"]) == ""


# ---------- what counts as a correction ----------

def item(**fields: Any) -> dict:
    return {"date": "19.11.2026", "category": "Food", "amount": 350.0, "currency": "дин",
            "who": "Azat", "comment": "кофе", "proposed": "Other", **fields}


def test_changed_category_is_a_correction() -> None:
    assert cm.correction_of(item(), merchant="Maxi", today="19.11.2026") == cm.Correction(
        "19.11.2026", "кофе", "Maxi", "Other", "Food")


@pytest.mark.parametrize("fields", [
    {"proposed": "Food"}, {"comment": " "}, {"products": 3}],
    ids=["unchanged", "no comment", "several products"])
def test_not_a_correction(fields: dict) -> None:
    assert cm.correction_of(item(**fields), merchant="", today="19.11.2026") is None


def test_receipt_groups_count_their_products() -> None:
    items = [receipt_qr.Item("A", 1.0), receipt_qr.Item("B", 2.0), receipt_qr.Item("C", 3.0)]
    by_qr = receipt_qr.group_by_category(items, ["Food", "Food", "Other"])
    assert [e["products"] for e in by_qr] == [2, 1]
    by_photo = photo_input._group_by_bucket([
        {"name": "A", "amount": 1.0, "category": "Food", "group": "G"},
        {"name": "", "amount": 1.0, "category": "Food", "group": "G"}])
    assert [e["products"] for e in by_photo] == [2]


# ---------- the bot ----------

def _tap(ctx: Any, session: draft.DraftSession, payload: str) -> FakeQuery:
    query = FakeQuery(f"vx:{session.id}:{payload}")
    run(bot.vx_callback(make_update(query=query), ctx))
    return query


def _open(ctx: Any) -> draft.DraftSession:
    first, second = item(), item(comment="такси")
    return draft.add_draft(ctx.user_data, draft.DraftSession(
        items=[first, second], merchant="Shop"))


@pytest.fixture
def ctx() -> Any:
    return bot_context(sheets=FakeSheetsClient(), categories=CATS, currencies=["дин"],
                       allowed_users={111: "Azat"})


def sheets_of(ctx: Any) -> FakeSheetsClient:
    return bot.cfg(ctx).sheets  # type: ignore[return-value]


def test_save_keeps_only_the_changed_item(ctx: Any) -> None:
    session = _open(ctx)
    _tap(ctx, session, "setcat:1:Transport")
    assert sheets_of(ctx).corrections == []  # not before the save
    _tap(ctx, session, "save")
    [saved] = sheets_of(ctx).corrections
    assert saved[1:] == ["такси", "Shop", "Food", "Transport"]
    _tap(ctx, session, "save")  # a double tap adds nothing
    assert len(sheets_of(ctx).corrections) == 1


def test_changed_back_or_cancelled_is_not_kept(ctx: Any) -> None:
    session = _open(ctx)
    _tap(ctx, session, "setcat:0:Sport")
    _tap(ctx, session, "setcat:0:Food")
    _tap(ctx, session, "save")
    session = _open(ctx)
    _tap(ctx, session, "setcat:0:Sport")
    _tap(ctx, session, "cancel")
    assert sheets_of(ctx).corrections == []


def test_failed_correction_write_keeps_the_saved_expense(
        ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(rows: list) -> None:
        raise RuntimeError("APIError 429")
    monkeypatch.setattr(sheets_of(ctx), "append_corrections", broken)
    session = _open(ctx)
    _tap(ctx, session, "setcat:0:Sport")
    _tap(ctx, session, "save")
    assert len(sheets_of(ctx).appended_rows) == 2 and session.closed


def test_failed_card_edit_after_the_save_keeps_the_correction(ctx: Any) -> None:
    session = _open(ctx)
    _tap(ctx, session, "setcat:0:Sport")
    query = FakeQuery(f"vx:{session.id}:save")

    async def broken(text: str, **kw: Any) -> None:
        raise TimedOut()
    query.edit_message_text = broken  # type: ignore[method-assign]
    with pytest.raises(TimedOut):
        run(bot.vx_callback(make_update(query=query), ctx))
    assert [c[1] for c in sheets_of(ctx).corrections] == ["кофе"]


def _with_memory(ctx: Any) -> None:
    sheets = sheets_of(ctx)
    sheets._data_values = [["Date", "Category", "Amount", "Currency", "Who", "Comment"],
                           ["01.12.2026", "Transport", "500", "дин", "Azat", "такси"]]
    sheets.corrections = [["01.12.2026", "кофе", "", "Food", "Sport"], ["", "short row"]]


def test_typed_text_gets_hints(ctx: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    _with_memory(ctx)
    got: list[str] = []
    monkeypatch.setattr(bot.text_input.voice_input, "extract_expenses",
                        lambda *a, hints="", **kw: got.append(hints) or {"expenses": []})
    run(bot.text_expense(make_update("кофе 350"), ctx))
    assert line("кофе", "Sport") in got[0] and line("такси", "Transport") in got[0]


@pytest.mark.parametrize("kind", ["voice", "photo"])
def test_voice_and_receipt_get_hints(ctx: Any, monkeypatch: pytest.MonkeyPatch,
                                     kind: str) -> None:
    _with_memory(ctx)
    got: list[str] = []
    monkeypatch.setattr(bot.vx, "transcribe", lambda b: "кофе триста")
    for module, name in ((bot.vx, "extract_expenses"), (bot.px, "extract_receipt")):
        monkeypatch.setattr(module, name,
                            lambda *a, hints="", **kw: got.append(hints) or {"expenses": []})

    class _File:
        async def download_as_bytearray(self) -> bytearray:
            return bytearray(b"data")

    async def get_file(file_id: str) -> _File:
        return _File()

    ctx.bot = FakeBot()
    ctx.bot.get_file = get_file
    upd = make_update(bot=ctx.bot)
    upd.message.voice = upd.message.audio = SimpleNamespace(file_id="v")
    upd.message.photo, upd.message.document = [SimpleNamespace(file_id="p")], None
    run((bot.voice_handler if kind == "voice" else bot.photo_handler)(upd, ctx))
    assert line("кофе", "Sport") in got[0]


def test_unreadable_sheet_still_parses_the_expense(ctx: Any,
                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: Any) -> Any:
        raise RuntimeError("APIError 503")
    monkeypatch.setattr(sheets_of(ctx), "read_corrections", broken)
    monkeypatch.setattr(bot, "load_expense_rows", broken)
    assert bot.load_memory(bot.cfg(ctx)).hints(["кофе"]) == ""


class _Claude:
    """Stands in for llm.client(): keeps the prompts, answers with an empty object."""

    def __init__(self) -> None:
        self.prompts: list[str] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw: Any) -> SimpleNamespace:
        content = kw["messages"][0]["content"]
        self.prompts.append(content if isinstance(content, str) else content[-1]["text"])
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="{}")])


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> _Claude:
    fake = _Claude()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setattr(llm, "client", lambda: fake)
    return fake


def test_hints_reach_the_voice_and_photo_prompts(claude: _Claude) -> None:
    common = (CATS, ["дин"], "01.12.2026", "Azat", "дин")
    voice_input.extract_expenses("кофе", *common, hints="HINTS")
    photo_input.extract_receipt(b"img", "image/jpeg", *common, hints="HINTS")
    assert ["HINTS" in p for p in claude.prompts] == [True, True]


def test_qr_receipt_items_are_searched(claude: _Claude, monkeypatch: pytest.MonkeyPatch) -> None:
    invoice = SimpleNamespace(is_sale=True, number="1", total=90.0,
                              time=datetime(2026, 12, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(receipt_qr, "find_qr_url", lambda image: "url")
    monkeypatch.setattr(receipt_qr, "parse_url", lambda url: invoice)
    monkeypatch.setattr(receipt_qr, "fetch_items",
                        lambda inv, net: ([receipt_qr.Item("HLEB", 90.0)], "Shop"))
    # Enough common texts to push «хлеб» out unless it is searched for.
    rows = [row("Food", f"частое слово{n}") for n in range(40) for _ in range(2)]
    receipt_qr.read_receipt(b"", None, CATS, ["дин"], "01.12.2026", "Azat", "дин",
                            memory=cm.Memory([*rows, row("Food", "хлеб")], [], CATS))
    assert line("хлеб", "Food") in claude.prompts[0] and "1. HLEB" in claude.prompts[0]


def test_card_payment_gets_history_and_corrections(ctx: Any, claude: _Claude) -> None:
    _with_memory(ctx)
    app = SimpleNamespace(bot_data=ctx.bot_data, user_data={111: {}}, bot=FakeBot())
    run(card_payment_bot.handle(app, 111, "Maxi 500 RSD", bot.load_expense_rows))
    assert line("кофе", "Sport") in claude.prompts[0]
    assert line("такси", "Transport") in claude.prompts[0]


def test_receipt_draft_keeps_its_shop() -> None:
    assert draft.session_from_receipt([item()], who="Azat", merchant="Lidl").merchant == "Lidl"


# ---------- the Corrections sheet ----------

class _Worksheet:
    def __init__(self, values: list[list[str]]) -> None:
        self.values = values

    def get_all_values(self) -> list[list[str]]:
        return [list(r) for r in self.values]

    def row_values(self, n: int) -> list[str]:
        return list(self.values[n - 1]) if len(self.values) >= n else []

    def update(self, *, range_name: str, values: list[list[str]], **kw: Any) -> None:
        assert range_name == "A1"
        self.values[:len(values)] = values

    def append_rows(self, rows: list[list[str]], *, value_input_option: str) -> None:
        assert value_input_option == "RAW"  # «=…» in a comment stays text
        self.values.extend(rows)


class _Spreadsheet:
    def __init__(self) -> None:
        self.ws: _Worksheet | None = None

    def worksheet(self, name: str) -> _Worksheet:
        import gspread
        assert name == "Corrections"
        if self.ws is None:
            raise gspread.WorksheetNotFound(name)
        return self.ws

    def add_worksheet(self, **kw: Any) -> _Worksheet:
        self.ws = _Worksheet([])
        return self.ws


def test_corrections_sheet_is_created_on_the_first_write_and_read_back() -> None:
    spreadsheet = _Spreadsheet()
    client = GspreadSheetsClient(spreadsheet)
    assert cm.read_corrections(client) == []
    first, second = fix("кофе", "Food"), fix("такси", "Transport")
    cm.save_corrections(client, [first])
    cm.save_corrections(client, [second])
    assert spreadsheet.ws is not None and spreadsheet.ws.values[0] == CORRECTIONS_HEADERS
    assert cm.read_corrections(client) == [first, second]
    assert len(CORRECTIONS_HEADERS) == len(first.to_row())


def test_bootstrap_creates_the_corrections_sheet_with_headers() -> None:
    from unittest.mock import MagicMock

    import gspread

    filled = MagicMock()  # the other worksheets exist and have content
    filled.row_values.return_value = filled.col_values.return_value = ["Date", "Large"]
    created = _Worksheet([])

    def worksheet(name: str) -> Any:
        if name == "Corrections":
            raise gspread.WorksheetNotFound(name)
        return filled

    client = GspreadSheetsClient(SimpleNamespace(
        worksheet=worksheet, add_worksheet=lambda **kw: created))
    changed = client.ensure_sheets()
    assert changed["corrections_created"] and changed["corrections_seeded"]
    assert created.values == [CORRECTIONS_HEADERS]

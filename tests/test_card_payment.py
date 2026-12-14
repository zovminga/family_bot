"""Card payment: notification text → Charge, repeats, same amount in Data."""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from family_bot import card_payment as cp
from family_bot.sheet_data import Row

CATS = ["Food", "Sport", "Transport", "Other"]
CURS = ["дин", "€", "$"]
# Made-up notifications in the format of the banks checked on the owner's phone.
RAIFFEISEN = ("Plaćanje karticom 4054**1111 | Iznos 4.700,00 RSD | "
              "Gde: FITPASS ONLINE BEOGRAD RS | Raspoloživo 12.345,67 RSD")
YETTEL = ("Transakcija je izvršena Karticom 5574****2222, iznos: 672.00 RSD, "
          "05.12.2026, Yandex Go Belgrade. Trenutno raspolozivo: 9.999,00 RSD")


class FakeAnthropic:
    """Stands in for anthropic.Anthropic: returns a fixed reply, records prompts."""

    reply: dict = {}
    prompts: list[str] = []

    def __init__(self, *args: Any, **kw: Any) -> None:
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw: Any) -> SimpleNamespace:
        FakeAnthropic.prompts.append(kw["messages"][0]["content"])
        block = SimpleNamespace(type="text", text=json.dumps(FakeAnthropic.reply))
        return SimpleNamespace(content=[block])


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> type[FakeAnthropic]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=FakeAnthropic))
    FakeAnthropic.reply = {"charge": False}
    FakeAnthropic.prompts = []
    return FakeAnthropic


def row(day: date, category: str, amount: float, comment: str, currency: str = "дин") -> Row:
    return Row(date=day, month=day.strftime("%Y-%m"), category=category, amount=amount,
               currency=currency, who="Azat", comment=comment)


def read(text: str = RAIFFEISEN, examples: list[tuple[str, str]] | None = None) -> Any:
    return cp.read_charge(text, categories=CATS, currencies=CURS, default_currency="дин",
                          examples=examples or [])


# ---------- reading the notification ----------

def test_charge_is_read_and_snapped(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"charge": True, "amount": 4700, "currency": "RSD",
                    "merchant": "Fitpass", "category": "sport"}
    assert read() == cp.Charge(amount=4700.0, currency="дин", merchant="Fitpass",
                               category="Sport")
    assert RAIFFEISEN in claude.prompts[0]


@pytest.mark.parametrize("reply", [
    {"charge": False},
    {"charge": True, "amount": 0, "currency": "дин", "merchant": "X", "category": "Food"},
    {"charge": True, "currency": "дин", "merchant": "X", "category": "Food"},
    {"charge": "yes", "amount": 5, "currency": "дин", "merchant": "X", "category": "Food"},
], ids=["not a charge", "zero", "no amount", "not strictly true"])
def test_no_charge(claude: type[FakeAnthropic], reply: dict) -> None:
    claude.reply = reply
    assert read() is None


def test_unknown_category_and_currency_fall_back(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"charge": True, "amount": 12.5, "currency": "XYZ",
                    "merchant": " Shop ", "category": "Космос"}
    assert read() == cp.Charge(amount=12.5, currency="дин", merchant="Shop", category="Other")


def test_past_categories_go_into_the_prompt(claude: type[FakeAnthropic]) -> None:
    read(YETTEL, examples=[("Yandex Go", "Transport")])
    assert "«Yandex Go» → категория «Transport»" in claude.prompts[0]


def test_without_api_key_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(RuntimeError):
        read()


# ---------- past categories ----------

def test_past_categories_found_in_text_most_used_first() -> None:
    day = date(2026, 12, 1)
    rows = [row(day, "Transport", 500, "Yandex Go"), row(day, "Transport", 700, "yandex go"),
            row(day, "Food", 300, "Yandex Go"), row(day, "Sport", 4700, "fitpass"),
            row(day, "Food", 1, "Go"), row(day, "Food", 1, "Maxi")]
    assert cp.past_categories(rows, YETTEL) == [("Yandex Go", "Transport")]
    assert cp.past_categories(rows, RAIFFEISEN) == [("fitpass", "Sport")]


# ---------- repeats ----------

FITPASS = cp.Charge(amount=4700.0, currency="дин", merchant="Fitpass", category="Sport")
NOW = datetime(2026, 12, 8, 17, 37)


def test_second_report_of_one_charge_is_a_repeat() -> None:
    seen: list = []
    assert cp.is_repeat(seen, 1, FITPASS, NOW) is False
    assert cp.is_repeat(seen, 1, FITPASS, NOW + timedelta(seconds=5)) is True


def test_other_person_amount_or_late_report_is_not_a_repeat() -> None:
    seen: list = []
    cp.is_repeat(seen, 1, FITPASS, NOW)
    assert cp.is_repeat(seen, 2, FITPASS, NOW) is False
    other = cp.Charge(amount=4700.0, currency="€", merchant="Fitpass", category="Sport")
    assert cp.is_repeat(seen, 1, other, NOW) is False
    assert cp.is_repeat(seen, 1, FITPASS, NOW + timedelta(minutes=11)) is False


# ---------- same amount in Data ----------

def test_same_in_data_matches_amount_currency_and_day() -> None:
    day = date(2026, 12, 8)
    hit = row(day, "Sport", 4700, "фитнес")
    rows = [row(day, "Sport", 4700, "x", currency="€"), row(date(2026, 12, 7), "Sport", 4700, "y"),
            hit]
    assert cp.same_in_data(rows, FITPASS, day) is hit
    assert cp.same_in_data(rows[:2], FITPASS, day) is None


def test_draft_item_uses_merchant_as_comment() -> None:
    assert cp.draft_item(FITPASS, today="08.12.2026") == {
        "comment": "Fitpass", "amount": 4700.0, "currency": "дин",
        "date": "08.12.2026", "category": "Sport"}

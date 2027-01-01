"""Receipt by fiscal QR: synthetic URLs and QR images, stubbed network and Claude. No real receipts."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import struct
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, Optional
from urllib.parse import quote

import pytest
import requests
import zxingcpp
from PIL import Image

from family_bot import receipt_qr as rq

CATS = ["Food", "Home", "Other"]
SOLD_AT = datetime(2026, 12, 12, 16, 43, 59, tzinfo=timezone.utc)  # 17:43 in Belgrade


def make_url(total: float = 1000.0, *, invoice_type: int = 0, transaction_type: int = 0,
             when: datetime = SOLD_AT, bad_md5: bool = False) -> str:
    """A verification URL laid out as TaxCore does, with made-up ids and signature."""
    body = (b"\x03" + b"TESTREQ1" + b"TESTSIG1" + struct.pack("<I", 4242)
            + struct.pack("<I", 7) + struct.pack("<Q", round(total * rq.AMOUNT_SCALE))
            + struct.pack(">Q", int(when.timestamp() * 1000))
            + bytes([invoice_type, transaction_type, 0]) + bytes(512))
    md5 = hashlib.md5(body).digest()
    if bad_md5:
        md5 = bytes(16)
    return rq.VERIFY_PREFIX + quote(base64.b64encode(body + md5).decode(), safe="")


def qr_jpeg(text: str, *, canvas: tuple[int, int] = (0, 0), scale: int = 4) -> bytes:
    """JPEG of a QR, optionally small in the corner of a larger white page."""
    qr = Image.fromarray(zxingcpp.create_barcode(text, zxingcpp.BarcodeFormat.QRCode)
                         .to_image(scale=scale))
    page = Image.new("L", (max(canvas[0], qr.width), max(canvas[1], qr.height)), 255)
    page.paste(qr, (0, 0))
    out = io.BytesIO()
    page.save(out, "JPEG", quality=90)
    return out.getvalue()


@pytest.fixture(autouse=True)
def pauses(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Pauses between attempts, recorded instead of slept."""
    slept: list[float] = []
    monkeypatch.setattr(rq, "time", SimpleNamespace(sleep=slept.append, monotonic=lambda: 0.0))
    return slept


# ---------- QR ----------

def test_url_is_parsed_offline() -> None:
    inv = rq.parse_url(make_url(1926.93))
    assert inv is not None
    assert inv.number == "TESTREQ1-TESTSIG1-4242"
    assert inv.total == pytest.approx(1926.93)
    assert inv.time == SOLD_AT.replace(microsecond=0) and inv.is_sale


@pytest.mark.parametrize("url", [
    make_url(bad_md5=True), "https://suf.purs.gov.rs/v/?vl=", "https://example.test/v/?vl=AAAA",
    rq.VERIFY_PREFIX + "not*base64",
], ids=["bad md5", "empty", "other site", "not base64"])
def test_bad_url_is_not_a_receipt(url: str) -> None:
    assert rq.parse_url(url) is None


@pytest.mark.parametrize("invoice_type, transaction_type", [(0, 1), (2, 0), (3, 0)],
                         ids=["refund", "copy", "training"])
def test_not_a_sale(invoice_type: int, transaction_type: int) -> None:
    inv = rq.parse_url(make_url(invoice_type=invoice_type, transaction_type=transaction_type))
    assert inv is not None and not inv.is_sale


def test_qr_found_on_whole_photo_and_on_a_part() -> None:
    url = make_url()
    assert rq.find_qr_url(qr_jpeg(url)) == url
    # Small QR in the corner of a big page: found only on an enlarged tile.
    small = qr_jpeg(url, canvas=(1400, 1800), scale=1)
    assert rq.find_qr_url(small) == url


def test_qr_with_default_port_is_the_same_receipt() -> None:
    url = make_url(1926.93)
    with_port = url.replace(rq.SITE, rq.SITE + ":443")
    assert rq.find_qr_url(qr_jpeg(with_port)) == with_port
    inv, plain = rq.parse_url(with_port), rq.parse_url(url)
    assert inv is not None and plain is not None
    assert (inv.number, inv.total) == (plain.number, plain.total)
    assert rq.parse_url(url.replace(rq.SITE, rq.SITE + ":444")) is None


def test_no_qr_or_not_an_image() -> None:
    blank = io.BytesIO()
    Image.new("L", (200, 200), 255).save(blank, "JPEG")
    assert rq.find_qr_url(blank.getvalue()) is None
    assert rq.find_qr_url(b"not an image") is None
    assert rq.find_qr_url(qr_jpeg("https://example.test/menu")) is None


# ---------- items from the site ----------

JOURNAL = "\r\n".join([
    "============ ФИСКАЛНИ РАЧУН ============",
    "Назив   Цена         Кол.         Укупно",
    "Test bread/KOM/0000001 (Ђ)              ",
    "       100,00          2          200,00",
    "Very long test product name that wraps  ",
    "onto two lines/KOM/0000002 (Е)          ",
    "     1.000,50          1        1.000,50",
    "----------------------------------------",
    "Укупан износ:                   1.200,50",
])


def test_journal_items() -> None:
    assert rq.items_from_journal(JOURNAL) == [
        rq.Item("Test bread", 200.0),
        rq.Item("Very long test product name that wraps onto two lines", 1000.5)]
    assert rq.items_from_journal("no items here") == []


@pytest.mark.parametrize("raw, clean", [
    ("Pringles/KOM/0207357", "Pringles"), ("Milk 1L/L/12", "Milk 1L"), ("Bread", "Bread"),
    ("Name (Ђ)", "Name"),
])
def test_clean_name(raw: str, clean: str) -> None:
    assert rq.clean_name(raw) == clean


class FakeNet:
    """Answers by request kind; an Exception value is raised."""

    def __init__(self, json_body: Any = None, page: Any = "", spec: Any = None) -> None:
        self.answers = {"json": json_body, "page": page, "spec": spec}
        self.calls: list[str] = []
        self.net = rq.Net(get=self._get, post=self._post)

    def _answer(self, kind: str) -> bytes:
        self.calls.append(kind)
        value = self.answers[kind]
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, bytes) else json.dumps(value).encode() \
            if not isinstance(value, str) else value.encode()

    def _get(self, url: str, headers: dict) -> bytes:
        return self._answer("json" if headers.get("Accept") == "application/json" else "page")

    def _post(self, url: str, form: dict, headers: dict) -> bytes:
        assert url == rq.SPECIFICATIONS_URL and form["token"] == "tok-1"
        assert form["invoiceNumber"] == "TESTREQ1-TESTSIG1-4242"
        return self._answer("spec")


INVOICE = rq.parse_url(make_url(1200.5))
PAGE = "<script>viewModel.Token('tok-1');</script>"


def test_items_from_official_json() -> None:
    net = FakeNet(json_body={"invoiceRequest": {"businessName": "TEST SHOP", "items": [
        {"name": "Test bread/KOM/1", "totalPrice": 200.0}]}, "journal": JOURNAL})
    assert rq.fetch_items(INVOICE, net.net) == ([rq.Item("Test bread", 200.0)], "TEST SHOP")
    assert net.calls == ["json"]


def test_items_from_specifications_when_json_has_none() -> None:
    net = FakeNet(json_body={"invoiceRequest": {"businessName": "TEST SHOP"}}, page=PAGE,
                  spec={"success": True, "items": [{"name": "Soap/KOM/2", "total": 99.0}]})
    assert rq.fetch_items(INVOICE, net.net) == ([rq.Item("Soap", 99.0)], "TEST SHOP")


def test_items_from_journal_when_specifications_fail() -> None:
    net = FakeNet(json_body={"invoiceRequest": {}, "journal": JOURNAL}, page=PAGE,
                  spec={"success": False})
    items, _ = rq.fetch_items(INVOICE, net.net)
    assert [i.total for i in items] == [200.0, 1000.5]


def test_site_down_gives_no_items(pauses: list[float]) -> None:
    down = requests.ConnectionError("down")
    net = FakeNet(json_body=down, page=down, spec=down)
    assert rq.fetch_items(INVOICE, net.net) == ([], "")
    assert pauses == list(rq.RETRY_PAUSES_SEC)


def test_site_recovers_on_a_later_attempt(monkeypatch: pytest.MonkeyPatch) -> None:
    down = requests.HTTPError("400")
    net = FakeNet(json_body=down, page=down)
    slept: list[float] = []

    def sleep(pause: float) -> None:
        slept.append(pause)
        if len(slept) == 2:
            net.answers["json"] = {"invoiceRequest": {"items": [{"name": "A", "totalPrice": 5}]}}

    monkeypatch.setattr(rq.time, "sleep", sleep)
    assert rq.fetch_items(INVOICE, net.net) == ([rq.Item("A", 5.0)], "")
    assert slept == list(rq.RETRY_PAUSES_SEC[:2])


def test_no_new_attempt_after_the_budget(monkeypatch: pytest.MonkeyPatch,
                                         pauses: list[float]) -> None:
    ticks = iter([0.0, 20.0, 39.0])  # start, after attempt 1, after attempt 2
    monkeypatch.setattr(rq.time, "monotonic", lambda: next(ticks))
    down = requests.Timeout()
    rq.fetch_items(INVOICE, FakeNet(json_body=down, page=down).net)
    assert pauses == [rq.RETRY_PAUSES_SEC[0]]


def test_answer_without_items_is_not_asked_again(pauses: list[float]) -> None:
    net = FakeNet(json_body={"invoiceRequest": {}}, page="no token")
    assert rq.fetch_items(INVOICE, net.net) == ([], "") and pauses == []


# ---------- Category and the whole receipt ----------

class FakeAnthropic:
    reply: dict = {}
    prompts: list[str] = []

    def __init__(self, *args: Any, **kw: Any) -> None:
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kw: Any) -> SimpleNamespace:
        FakeAnthropic.prompts.append(kw["messages"][0]["content"])
        return SimpleNamespace(content=[SimpleNamespace(type="text",
                                                        text=json.dumps(FakeAnthropic.reply))])


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch) -> type[FakeAnthropic]:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("TZ_NAME", "Europe/Belgrade")
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=FakeAnthropic))
    FakeAnthropic.reply, FakeAnthropic.prompts = {}, []
    return FakeAnthropic


def test_group_by_category_sums_in_python_and_counts_repeats() -> None:
    items = [rq.Item("Chips", 100.0), rq.Item("Soap", 50.0), rq.Item("Chips", 100.0)]
    assert rq.group_by_category(items, ["Food", "Home", "Food"]) == [
        {"comment": "Chips ×2", "amount": 200.0, "category": "Food", "products": 1},
        {"comment": "Soap", "amount": 50.0, "category": "Home", "products": 1}]


def test_categorize_snaps_and_fills_missing(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"categories": ["food", "Космос"]}
    items = [rq.Item("Bread", 1.0), rq.Item("Rocket", 2.0), rq.Item("Soap", 3.0)]
    assert rq.categorize(items, CATS) == ["Food", "Other", "Other"]
    assert "1. Bread" in claude.prompts[0] and "- Home" in claude.prompts[0]


def vision_stub(calls: list) -> Any:
    def vision(*args: Any, **kw: Any) -> dict:
        calls.append(args)
        return {"expenses": [{"comment": "x", "amount": 1.0, "category": "Food",
                              "currency": "дин", "date": "01.01.2026"}],
                "merchant": "Photo shop", "note": ""}
    return vision


def read(image: bytes, net: FakeNet, calls: Optional[list] = None) -> dict:
    return rq.read_receipt(image, "image/jpeg", CATS, ["дин", "€"], "14.12.2026", "Ann",
                           "€", net=net.net, vision=vision_stub(calls if calls is not None else []))


def test_receipt_by_qr(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"categories": ["Food", "Home"]}
    net = FakeNet(json_body={"invoiceRequest": {"businessName": "TEST SHOP", "items": [
        {"name": "Bread/KOM/1", "totalPrice": 1000.0},
        {"name": "Soap/KOM/2", "totalPrice": 200.5}]}})
    result = read(qr_jpeg(make_url(1200.5)), net)
    assert result["source"] == "qr" and result["merchant"] == "TEST SHOP"
    assert result["receipt"] == "TESTREQ1-TESTSIG1-4242" and result["note"] == ""
    assert result["expenses"] == [
        {"comment": "Bread", "amount": 1000.0, "category": "Food", "products": 1, "currency": "дин",
         "date": "12.12.2026", "receipt": "TESTREQ1-TESTSIG1-4242"},
        {"comment": "Soap", "amount": 200.5, "category": "Home", "products": 1, "currency": "дин",
         "date": "12.12.2026", "receipt": "TESTREQ1-TESTSIG1-4242"}]


def test_items_not_matching_total_are_warned(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"categories": ["Food"]}
    net = FakeNet(json_body={"invoiceRequest": {"items": [{"name": "A", "totalPrice": 900}]}})
    note = read(qr_jpeg(make_url(1200.5)), net)["note"]
    assert note.startswith("⚠️ Сумма позиций 900 дин") and "1 200,5" in note


def test_date_is_receipt_day_in_family_zone(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"categories": ["Food"]}
    late = datetime(2026, 12, 12, 23, 30, tzinfo=timezone.utc)  # 00:30 on the 13th in Belgrade
    net = FakeNet(json_body={"invoiceRequest": {"items": [{"name": "A", "totalPrice": 5}]}})
    assert read(qr_jpeg(make_url(5, when=late)), net)["expenses"][0]["date"] == "13.12.2026"


def test_refund_gets_a_reply_and_no_draft() -> None:
    calls: list = []
    result = read(qr_jpeg(make_url(transaction_type=1)), FakeNet(), calls)
    assert result["reply"] == rq.NOT_A_SALE and result["expenses"] == [] and calls == []


@pytest.mark.parametrize("image, net", [
    (b"no qr", FakeNet()),
    (qr_jpeg(make_url(bad_md5=True)), FakeNet()),
    (qr_jpeg(make_url()), FakeNet(json_body=requests.Timeout(), page=requests.Timeout())),
], ids=["no qr", "bad md5", "site down"])
def test_falls_back_to_photo(image: bytes, net: FakeNet) -> None:
    calls: list = []
    result = read(image, net, calls)
    assert len(calls) == 1 and result["source"] == "photo"
    assert result["merchant"] == "Photo shop" and result["receipt"] == ""


def test_unencoded_plus_in_url_is_base64_not_space() -> None:
    url = make_url()
    raw_value = url[len(rq.VERIFY_PREFIX):].replace("%2B", "+")
    assert rq.parse_url(rq.VERIFY_PREFIX + raw_value) is not None


def test_journal_discount_line_does_not_end_the_items() -> None:
    journal = "\n".join([
        "Назив   Цена         Кол.         Укупно",
        "Bread/KOM/1 (Ђ)",
        "       100,00          1          100,00",
        "Discount (Ђ)",
        "       -10,00          1          -10,00",
        "----------------------------------------",
    ])
    assert [i.total for i in rq.items_from_journal(journal)] == [100.0, -10.0]


def test_claude_failure_on_items_falls_back_to_photo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)  # categorize raises
    calls: list = []
    net = FakeNet(json_body={"invoiceRequest": {"items": [{"name": "A", "totalPrice": 5}]}})
    result = read(qr_jpeg(make_url(5)), net, calls)
    assert len(calls) == 1 and result["source"] == "photo"


def test_photo_path_hints_at_a_close_up_of_the_qr() -> None:
    assert rq.CLOSE_UP_HINT in read(b"no qr", FakeNet())["note"]


def test_qr_without_items_shows_the_receipt_total() -> None:
    down = requests.Timeout()
    note = read(qr_jpeg(make_url(1200.5)), FakeNet(json_body=down, page=down))["note"]
    assert "Итог чека: 1 200,5" in note and rq.CLOSE_UP_HINT not in note


def test_prompt_has_item_amounts(claude: type[FakeAnthropic]) -> None:
    claude.reply = {"categories": ["Food"]}
    rq.categorize([rq.Item("Bread", 120.5)], CATS)
    assert "1. Bread — 120.5 дин" in claude.prompts[0]

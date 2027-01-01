"""Card payment end to end: keys in config, the web server, the Draft card in Telegram."""
from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections import defaultdict
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Optional

import pytest
import tornado.httpclient

from family_bot import card_payment as cp
from family_bot import card_payment_bot as cpb
from family_bot import clock
from family_bot import config
from family_bot import draft_expense as draft
from family_bot import web
from family_bot.sheet_data import Row
from tests.conftest import FakeSheetsClient

KEY_ANN = "ann-key-0123456789abcdef"
KEY_BOB = "bob-key-0123456789abcdef"
ALLOWED = {111: "Ann", 222: "Bob"}
# Made-up notification: card digits and balance must never reach the card or the log.
TEXT = ("Plaćanje karticom 4054**1111 | Iznos 4.700,00 RSD | "
        "Gde: FITPASS ONLINE BEOGRAD RS | Raspoloživo 12.345,67 RSD")
FITPASS = cp.Charge(amount=4700.0, currency="дин", merchant="Fitpass", category="Sport")


def run(coro: Any) -> Any:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


# ---------- CARD_PAYMENT_KEYS ----------

def load(raw: str) -> config.Config:
    return config.load({"ALLOWED_USERS": "111:Ann,222:Bob", config.CARD_PAYMENT_KEYS_ENV: raw})


def test_keys_map_to_allowlisted_people() -> None:
    cfg = load(f"{KEY_ANN}:111, {KEY_BOB}:222")
    assert cfg.card_payment_keys == {KEY_ANN: 111, KEY_BOB: 222}


@pytest.mark.parametrize("raw", ["short:111", f"{KEY_ANN}:abc", f"{KEY_ANN}", "bad key!!!!!!!!!!!!:111",
                                 f"{KEY_ANN}:333"])
def test_bad_pair_is_one_problem_line_without_the_key(raw: str) -> None:
    cfg = load(raw)
    assert cfg.card_payment_keys == {}
    [line] = [p for p in cfg.problems if config.CARD_PAYMENT_KEYS_ENV in p]
    assert " — " in line and "\n" not in line and KEY_ANN not in line


def test_no_keys_means_feature_off() -> None:
    cfg = load("")
    assert cfg.card_payment_keys == {}
    assert not any(config.CARD_PAYMENT_KEYS_ENV in p for p in cfg.problems)


def test_user_for_key() -> None:
    keys = {KEY_ANN: 111}
    assert web.user_for_key(KEY_ANN, keys) == 111
    assert web.user_for_key(KEY_BOB, keys) is None
    assert web.user_for_key("", {"": 1}) is None


# ---------- the Draft card ----------

class FakeBot:
    def __init__(self, error: Optional[Exception] = None) -> None:
        self.sent: list[tuple[int, str, Any]] = []
        self.error = error

    async def send_message(self, chat_id: int, text: str, **kw: Any) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append((chat_id, text, kw.get("reply_markup")))


def fake_app(sheets: Any = "default", bot: Optional[FakeBot] = None) -> SimpleNamespace:
    settings = config.Config(
        allowed_users=ALLOWED, categories=["Food", "Sport", "Other"],
        sheets=FakeSheetsClient() if sheets == "default" else sheets,
        card_payment_keys={KEY_ANN: 111})
    return SimpleNamespace(bot=bot or FakeBot(), bot_data={config.KEY: settings},
                           user_data=defaultdict(dict))


@pytest.fixture
def charge(monkeypatch: pytest.MonkeyPatch) -> list[Optional[cp.Charge]]:
    """read_charge stub: returns the first item of the list; records the texts."""
    result: list[Optional[cp.Charge]] = [FITPASS]
    monkeypatch.setattr(cp, "read_charge", lambda text, **kw: result[0])
    monkeypatch.setattr(clock, "now", lambda: datetime(2026, 12, 8, 17, 37))
    return result


def no_rows(sheets: Any) -> list[Row]:
    return []


def test_charge_becomes_a_draft_card_in_the_persons_chat(charge: list) -> None:
    app = fake_app()
    run(cpb.handle(app, 111, TEXT, no_rows))  # type: ignore[arg-type]
    [(chat_id, text, markup)] = app.bot.sent
    assert chat_id == 111
    assert "Fitpass" in text and "4 700" in text and "Sport" in text and "Ann" in text
    assert cp.SOURCE in text
    assert "4054" not in text and "12.345" not in text  # card digits and balance stay out
    assert markup.inline_keyboard
    [session] = app.user_data[111][draft.KEY_DRAFTS].values()
    assert session.items[0]["comment"] == session.merchant == "Fitpass"
    assert draft.get_draft(app.user_data[111], session.id) is session


def test_second_report_of_the_same_charge_sends_nothing(charge: list) -> None:
    app = fake_app()
    run(cpb.handle(app, 111, TEXT, no_rows))  # type: ignore[arg-type]
    run(cpb.handle(app, 111, "Potvrda plaćanja karticom Iznos: 4700.00RSD", no_rows))  # type: ignore[arg-type]
    assert len(app.bot.sent) == 1


@pytest.mark.parametrize("text, result, sheets", [
    ("Akcija! Novi krediti", [FITPASS], "default"),  # no digits: no Claude call
    (TEXT, [None], "default"),                       # not a charge
    (TEXT, [FITPASS], None),                         # Sheets not set up
], ids=["no digits", "not a charge", "no sheets"])
def test_nothing_is_sent(charge: list, text: str, result: list, sheets: Any) -> None:
    charge[0] = result[0]
    app = fake_app(sheets=sheets)
    run(cpb.handle(app, 111, text, no_rows))  # type: ignore[arg-type]
    assert app.bot.sent == []


def test_same_amount_in_data_is_warned_on_the_card(charge: list) -> None:
    app = fake_app()
    rows = [Row(date=date(2026, 12, 8), month="2026-12", category="Sport", amount=4700.0,
                currency="дин", who="Ann", comment="фитнес")]
    run(cpb.handle(app, 111, TEXT, lambda sheets: rows))  # type: ignore[arg-type]
    [(_, text, _)] = app.bot.sent
    assert "Похожая трата уже есть" in text and "08.12.2026" in text and "фитнес" in text


def test_failure_is_logged_without_the_text(monkeypatch: pytest.MonkeyPatch,
                                            caplog: pytest.LogCaptureFixture) -> None:
    def broken(text: str, **kw: Any) -> None:
        raise RuntimeError("claude down")

    monkeypatch.setattr(cp, "read_charge", broken)
    app = fake_app()
    with caplog.at_level(logging.ERROR):
        run(cpb.handle(app, 111, TEXT, no_rows))  # type: ignore[arg-type]
    assert "claude down" in caplog.text and "4054" not in caplog.text
    assert app.bot.sent == []


def test_blocked_bot_is_logged_not_raised(charge: list, caplog: pytest.LogCaptureFixture) -> None:
    from telegram.error import Forbidden

    app = fake_app(bot=FakeBot(error=Forbidden("bot was blocked by the user")))
    with caplog.at_level(logging.ERROR):
        run(cpb.handle(app, 111, TEXT, no_rows))  # type: ignore[arg-type]
    assert "blocked" in caplog.text
    app.bot.error = None  # the second notification of the charge gets the card
    run(cpb.handle(app, 111, TEXT, no_rows))  # type: ignore[arg-type]
    assert len(app.bot.sent) == 1


def test_duplicate_key_is_a_problem() -> None:
    cfg = load(f"{KEY_ANN}:111,{KEY_ANN}:222")
    assert cfg.card_payment_keys == {KEY_ANN: 111}
    assert any(config.CARD_PAYMENT_KEYS_ENV in p and KEY_ANN not in p for p in cfg.problems)


# ---------- the web server ----------

def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeApplication:
    """What web.serve uses of telegram.ext.Application."""

    def __init__(self) -> None:
        self.bot_data = {config.KEY: config.Config(allowed_users=ALLOWED,
                                                   card_payment_keys={KEY_ANN: 111})}
        self.bot = SimpleNamespace(set_webhook=self._set_webhook)
        self.update_queue: asyncio.Queue = asyncio.Queue()
        self.webhook: list[tuple[str, str]] = []
        self.calls: list[str] = []
        self.tasks: list[asyncio.Task] = []
        self.post_init = self._hook("post_init")
        self.post_stop = self._hook("post_stop")
        self.post_shutdown = self._hook("post_shutdown")

    def _hook(self, name: str) -> Any:
        async def hook(app: Any) -> None:
            self.calls.append(name)
        return hook

    async def _set_webhook(self, url: str, secret_token: str) -> None:
        self.webhook.append((url, secret_token))

    async def __aenter__(self) -> "FakeApplication":
        self.calls.append("initialize")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.calls.append("shutdown")

    async def start(self) -> None:
        self.calls.append("start")

    async def stop(self) -> None:
        self.calls.append("stop")

    def create_task(self, coro: Any) -> asyncio.Task:
        task = asyncio.ensure_future(coro)
        self.tasks.append(task)
        return task


def serve_and_post(requests: list[tuple[str, dict[str, str], bytes]]) -> tuple[FakeApplication, list, list]:
    """Start web.serve, send the requests, stop it; return app, status codes, handled payments."""
    app = FakeApplication()
    handled: list[tuple[int, str]] = []
    codes: list[int] = []
    port = free_port()

    async def on_card_payment(application: Any, user_id: int, text: str) -> None:
        handled.append((user_id, text))

    async def scenario() -> None:
        stop = asyncio.Event()
        server = asyncio.ensure_future(web.serve(
            app, port=port, url_path="telegram", webhook_url="https://bot.example.com/telegram",
            secret_token="s3cret", on_card_payment=on_card_payment, stop=stop))  # type: ignore[arg-type]
        client = tornado.httpclient.AsyncHTTPClient()
        try:
            for _ in range(50):
                if "start" in app.calls:
                    break
                await asyncio.sleep(0.02)
            await asyncio.sleep(0.05)
            for path, headers, body in requests:
                resp = await client.fetch(f"http://127.0.0.1:{port}/{path}", method="POST",
                                          headers=headers, body=body, raise_error=False)
                codes.append(resp.code)
            await asyncio.gather(*app.tasks)
        finally:
            stop.set()
            await server

    run(scenario())
    return app, codes, handled


def card(key: str, text: str = TEXT) -> tuple[str, dict[str, str], bytes]:
    return web.CARD_PAYMENT_PATH, {}, json.dumps({"key": key, "text": text}).encode()


def test_server_lifecycle_and_webhook() -> None:
    app, codes, _ = serve_and_post([])
    assert app.calls == ["initialize", "post_init", "start", "stop", "post_stop", "shutdown",
                         "post_shutdown"]
    assert app.webhook == [("https://bot.example.com/telegram", "s3cret")]


def test_card_payment_with_known_key_is_handled_for_its_owner() -> None:
    _, codes, handled = serve_and_post([card(KEY_ANN)])
    assert codes == [200] and handled == [(111, TEXT)]


@pytest.mark.parametrize("request_, code", [
    (card(KEY_BOB), 403),
    (card(""), 403),
    (card(KEY_ANN, text="  "), 400),
    ((web.CARD_PAYMENT_PATH, {}, b"not json"), 400),
    ((web.CARD_PAYMENT_PATH, {}, b"[1, 2]"), 400),
], ids=["unknown key", "no key", "empty text", "not json", "not an object"])
def test_bad_card_payment_is_refused(request_: tuple, code: int,
                                     caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        _, codes, handled = serve_and_post([request_])
    assert codes == [code] and handled == []
    assert KEY_BOB not in caplog.text and "4054" not in caplog.text


def test_telegram_update_needs_the_secret_header() -> None:
    update = json.dumps({"update_id": 1}).encode()
    app, codes, _ = serve_and_post([
        ("telegram", {web.TELEGRAM_SECRET_HEADER: "wrong"}, update),
        ("telegram", {web.TELEGRAM_SECRET_HEADER: "s3cret"}, update),
    ])
    assert codes == [403, 200]
    assert app.update_queue.qsize() == 1

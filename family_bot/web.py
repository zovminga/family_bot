"""Webhook server on Render: Telegram updates and Card payment notifications.

``Application.run_webhook`` serves one path only, so the bot runs its own
tornado server (tornado comes with python-telegram-bot[webhooks]):

- ``/<WEBHOOK_PATH>`` — Telegram updates, checked by the secret_token header,
  put into ``application.update_queue`` as ``run_webhook`` does;
- ``/<CARD_PAYMENT_PATH>`` — POST JSON ``{"key": ..., "text": ...}`` from the
  iOS Shortcuts automation. The key names the person (``CARD_PAYMENT_KEYS``);
  the text is handed to ``on_card_payment`` in a task, so the phone gets its
  answer at once and Claude runs after it.

The notification text holds card digits and the balance: it is never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import signal
from typing import Awaitable, Callable, Optional

import tornado.httpserver
import tornado.web
from telegram import Update
from telegram.ext import Application

from family_bot import config

logger = logging.getLogger(__name__)

CARD_PAYMENT_PATH = "card-payment"
TELEGRAM_SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
# Telegram updates and notifications are small; tornado's default allows 100 MB.
MAX_BODY_BYTES = 1024 * 1024

# (application, Telegram user id, notification text) -> handled.
OnCardPayment = Callable[[Application, int, str], Awaitable[None]]


def user_for_key(key: str, keys: dict[str, int]) -> Optional[int]:
    """
    Telegram id of the person a Card payment key belongs to.

    Every key is compared in constant time, so the answer time says nothing
    about which key is close.

    Parameters
    ----------
    key : str
        Key from the request.
    keys : dict[str, int]
        ``Config.card_payment_keys``.

    Returns
    -------
    Optional[int]
        The user id, or None for an unknown or empty key.
    """
    found = None
    for known, user_id in keys.items():
        if secrets.compare_digest(key.encode(), known.encode()):
            found = user_id
    return found if key else None


class TelegramHandler(tornado.web.RequestHandler):
    """POST /<WEBHOOK_PATH>: one Telegram update."""

    def initialize(self, bot_app: Application, secret_token: str) -> None:
        self.application_ = bot_app
        self.secret_token = secret_token

    async def post(self) -> None:
        sent = self.request.headers.get(TELEGRAM_SECRET_HEADER, "")
        if not secrets.compare_digest(sent.encode(), self.secret_token.encode()):
            self.set_status(403)
            return
        try:
            data = json.loads(self.request.body)
        except ValueError:
            self.set_status(400)
            return
        update = Update.de_json(data, self.application_.bot)
        await self.application_.update_queue.put(update)


class CardPaymentHandler(tornado.web.RequestHandler):
    """POST /<CARD_PAYMENT_PATH>: a bank notification from a household member's iPhone."""

    def initialize(self, bot_app: Application, on_card_payment: OnCardPayment) -> None:
        self.application_ = bot_app
        self.on_card_payment = on_card_payment

    async def post(self) -> None:
        try:
            data = json.loads(self.request.body)
        except ValueError:
            self.set_status(400)
            return
        if not isinstance(data, dict):
            self.set_status(400)
            return
        settings: Optional[config.Config] = self.application_.bot_data.get(config.KEY)
        keys = settings.card_payment_keys if settings is not None else {}
        user_id = user_for_key(str(data.get("key") or ""), keys)
        if user_id is None:
            logger.warning("Card payment with an unknown key refused")
            self.set_status(403)
            return
        text = str(data.get("text") or "").strip()
        if not text:
            self.set_status(400)
            return
        self.application_.create_task(self.on_card_payment(self.application_, user_id, text))
        self.write({"ok": True})


def routes(application: Application, *, url_path: str, secret_token: str,
           on_card_payment: OnCardPayment) -> tornado.web.Application:
    """The tornado app with both paths."""
    return tornado.web.Application([
        (f"/{url_path}", TelegramHandler,
         {"bot_app": application, "secret_token": secret_token}),
        (f"/{CARD_PAYMENT_PATH}", CardPaymentHandler,
         {"bot_app": application, "on_card_payment": on_card_payment}),
    ])


async def serve(application: Application, *, port: int, url_path: str, webhook_url: str,
                secret_token: str, on_card_payment: OnCardPayment,
                stop: Optional[asyncio.Event] = None) -> None:
    """
    Run the bot behind the server until SIGINT or SIGTERM.

    Same order as ``run_webhook``: initialize, post_init, set the webhook,
    start, then on a signal stop and shut down.

    Parameters
    ----------
    application : Application
        The built bot.
    port : int
        Port to listen on (Render's PORT).
    url_path : str
        Telegram webhook path (``config.WEBHOOK_PATH``).
    webhook_url : str
        Public URL Telegram posts to.
    secret_token : str
        Telegram's secret_token header value.
    on_card_payment : OnCardPayment
        Handles one Card payment notification.
    stop : asyncio.Event, optional
        Set to stop the server; SIGINT and SIGTERM set it too.
    """
    server = tornado.httpserver.HTTPServer(routes(
        application, url_path=url_path, secret_token=secret_token,
        on_card_payment=on_card_payment), max_body_size=MAX_BODY_BYTES)
    stop = stop or asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    async with application:
        if application.post_init:
            await application.post_init(application)
        server.listen(port, address="0.0.0.0")  # before set_webhook, as run_webhook does
        await application.bot.set_webhook(webhook_url, secret_token=secret_token)
        await application.start()
        logger.info("Listening on port %d: /%s and /%s", port, url_path, CARD_PAYMENT_PATH)
        await stop.wait()
        server.stop()
        await application.stop()
        if application.post_stop:
            await application.post_stop(application)
    if application.post_shutdown:
        await application.post_shutdown(application)


def run(application: Application, *, port: int, url_path: str, webhook_url: str,
        secret_token: str, on_card_payment: OnCardPayment) -> None:
    """Blocking ``serve`` for ``bot.main``."""
    asyncio.run(serve(application, port=port, url_path=url_path, webhook_url=webhook_url,
                      secret_token=secret_token, on_card_payment=on_card_payment))

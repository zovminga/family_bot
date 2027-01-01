"""Serbian fiscal receipt: items from the QR and the tax site, Claude Vision as the fallback.

``read_receipt`` is the one entry point for a receipt photo (ADR 0001):

1. zxing-cpp looks for the fiscal QR on the whole image, then on enlarged parts.
2. The verification URL is parsed offline: invoice number, total, time, type; the
   MD5 at its end must match, or the QR counts as not found.
3. Only a normal sale goes on. A refund, copy, proforma, training or advance
   receipt gets a text answer and no Draft.
4. Items come from suf.purs.gov.rs: the official JSON (``invoiceRequest.items``),
   else the page token and ``POST /specifications``, else the ``journal`` text.
   Failed requests are repeated for up to ``RETRY_BUDGET_SEC``.
5. One text call to Claude gives each item a Category; Python sums per Category.
6. No QR, a bad MD5 or no items from the site: ``photo_input.extract_receipt``
   reads the photo exactly as before.

Network calls go through ``Net`` and Claude through ``llm.client``, so tests
replace both. The receipt URL and its contents are never logged.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import logging
import os
import re
import struct
import time
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterator, Optional
from urllib.parse import unquote

import requests
import zxingcpp
from PIL import Image, ImageOps

from family_bot import clock, llm, photo_input
from family_bot.currency import format_amount
from family_bot.sheet_data import DATE_FMT, Row
from family_bot.category_memory import Memory
from family_bot.voice_input import _snap_category

logger = logging.getLogger(__name__)

SITE = "https://suf.purs.gov.rs"
VERIFY_PREFIX = f"{SITE}/v/?vl="
# Some POS print the default port in the QR: «https://suf.purs.gov.rs:443/v/?vl=…».
VERIFY_URL_RE = re.compile(re.escape(SITE) + r"(?::443)?/v/\?vl=")
SPECIFICATIONS_URL = f"{SITE}/specifications"
# Neutral client name, no personal data.
USER_AGENT = "Mozilla/5.0 (compatible; family-bot receipt reader)"
TIMEOUT_SEC = 10
# The site at times answers 400 or nothing to a valid URL, whatever the headers, then recovers.
RETRY_PAUSES_SEC = (2, 4, 8, 12)
# No new attempt starts later than this after the first one.
RETRY_BUDGET_SEC = 40
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
RECEIPT_CURRENCY = "дин"

# Layout of the decoded ``vl`` bytes (TaxCore «Create a QR Code»).
MD5_LEN = 16
MIN_QR_BYTES = 44 + MD5_LEN
INVOICE_TYPE_NORMAL = 0
TRANSACTION_SALE = 0
AMOUNT_SCALE = 10000

# QR search on parts: grids of overlapping tiles, each enlarged before decoding.
TILE_GRIDS = (2, 3)
TILE_OVERLAP = 0.25
TILE_SCALE = 2

# Item sum and receipt total may differ by rounding only.
TOTAL_TOLERANCE = 1.0
LLM_MAX_TOKENS = 1024
# «Name/KOM/0207357» → «Name»: unit and store code after the last two slashes.
ITEM_CODE_TAIL = re.compile(r"/[^/]{1,10}/\w+$")
# Tax label at the end of a journal name line: «Name (Ђ)».
JOURNAL_LABEL = re.compile(r"\s*\([^()]{1,3}\)\s*$")
JOURNAL_NUMBERS = re.compile(r"^\s*(-?[\d.]+,\d+)\s+(-?[\d.,]+)\s+(-?[\d.]+,\d+)\s*$")
SEPARATOR_CHARS = frozenset("-=")
TOKEN_RE = re.compile(r"viewModel\.Token\('([^']+)'\)")

NOT_A_SALE = ("🧾 Это не обычный чек продажи (возврат, копия или пробный чек). "
              "Такой чек не вношу.")
TOTAL_MISMATCH = "⚠️ Сумма позиций {items} не равна итогу чека {total}"
CLOSE_UP_HINT = ("💡 Сербский чек точнее по QR: сфотографируй большой QR внизу чека крупно, "
                 "чтобы он занял почти весь кадр.")
NO_ITEMS_BY_QR = ("⚠️ QR прочитан, но позиции по нему получить не удалось. Итог чека: {total}. "
                  "Сверь сумму или пришли фото еще раз позже.")
ALREADY_ENTERED = "⚠️ Этот чек уже внесён {date}"
# Card quote suffix by where the items came from.
SOURCE_LABELS = {"qr": "по QR", "photo": "по фото"}


@dataclass(frozen=True)
class Invoice:
    """What the fiscal QR says without the network."""

    url: str
    number: str  # requestedBy-signedBy-totalCounter
    total: float
    time: datetime  # aware, UTC
    invoice_type: int
    transaction_type: int

    @property
    def is_sale(self) -> bool:
        return (self.invoice_type == INVOICE_TYPE_NORMAL
                and self.transaction_type == TRANSACTION_SALE)


@dataclass(frozen=True)
class Item:
    name: str
    total: float


@dataclass(frozen=True)
class Net:
    """Network access: GET (url, headers) and POST (url, form, headers) → body bytes."""

    get: Callable[[str, dict], bytes]
    post: Callable[[str, dict, dict], bytes]


def _read_limited(resp: requests.Response) -> bytes:
    resp.raise_for_status()
    body = b""
    for chunk in resp.iter_content(CHUNK_BYTES):
        body += chunk
        if len(body) > MAX_RESPONSE_BYTES:
            raise ValueError("response too large")
    return body


def _get(url: str, headers: dict) -> bytes:
    with requests.get(url, headers={"User-Agent": USER_AGENT, **headers},
                      timeout=TIMEOUT_SEC, stream=True) as resp:
        return _read_limited(resp)


def _post(url: str, form: dict, headers: dict) -> bytes:
    with requests.post(url, data=form, headers={"User-Agent": USER_AGENT, **headers},
                       timeout=TIMEOUT_SEC, stream=True) as resp:
        return _read_limited(resp)


DEFAULT_NET = Net(get=_get, post=_post)


# ---------- QR ----------

def _decode(image: Image.Image) -> Optional[str]:
    for result in zxingcpp.read_barcodes(image):
        if VERIFY_URL_RE.match(result.text):
            return result.text
    return None


def _tiles(image: Image.Image) -> Iterator[Image.Image]:
    """Overlapping parts of the image, each enlarged ``TILE_SCALE`` times, one at a time."""
    width, height = image.size
    for n in TILE_GRIDS:
        tw, th = int(width / n * (1 + TILE_OVERLAP)), int(height / n * (1 + TILE_OVERLAP))
        for i in range(n):
            for j in range(n):
                left = min(int(i * width / n), width - tw)
                top = min(int(j * height / n), height - th)
                tile = image.crop((max(left, 0), max(top, 0), left + tw, top + th))
                yield tile.resize((tile.width * TILE_SCALE, tile.height * TILE_SCALE),
                                  Image.Resampling.BICUBIC)


def find_qr_url(image_bytes: bytes) -> Optional[str]:
    """
    The fiscal verification URL from a receipt photo.

    Parameters
    ----------
    image_bytes : bytes
        Photo as sent (JPEG, PNG, WebP…).

    Returns
    -------
    Optional[str]
        The ``https://suf.purs.gov.rs/v/?vl=…`` text, or None when no such QR is read.
    """
    try:
        image = ImageOps.exif_transpose(Image.open(io.BytesIO(image_bytes))).convert("L")
    except (OSError, ValueError):
        return None
    found = _decode(image)
    if found:
        return found
    for tile in _tiles(image):
        found = _decode(ImageOps.autocontrast(tile))
        if found:
            return found
    return None


def parse_url(url: str) -> Optional[Invoice]:
    """
    Read the receipt header from a verification URL, without the network.

    Parameters
    ----------
    url : str
        Text of the fiscal QR.

    Returns
    -------
    Optional[Invoice]
        None when the URL is not a verification URL, is cut, or its MD5 does not match.
    """
    prefix = VERIFY_URL_RE.match(url)
    if prefix is None:
        return None
    # unquote, not parse_qs: a «+» left unencoded by a POS is Base64, not a space.
    value = unquote(url[prefix.end():].split("&", 1)[0])
    if not value:
        return None
    try:
        raw = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(raw) < MIN_QR_BYTES or hashlib.md5(raw[:-MD5_LEN]).digest() != raw[-MD5_LEN:]:
        return None
    try:
        requested_by = raw[1:9].decode("ascii")
        signed_by = raw[9:17].decode("ascii")
    except UnicodeDecodeError:
        return None
    total_counter = struct.unpack("<I", raw[17:21])[0]
    total = struct.unpack("<Q", raw[25:33])[0] / AMOUNT_SCALE
    millis = struct.unpack(">Q", raw[33:41])[0]
    return Invoice(
        url=url, number=f"{requested_by}-{signed_by}-{total_counter}", total=total,
        time=datetime.fromtimestamp(millis / 1000, tz=timezone.utc),
        invoice_type=raw[41], transaction_type=raw[42])


# ---------- items from the site ----------

def clean_name(name: str) -> str:
    """
    Item name without the unit, store code and tax label.

    Parameters
    ----------
    name : str
        «Pringles Original/KOM/0207357 (Ђ)».

    Returns
    -------
    str
        «Pringles Original»; the input itself when nothing is left after cleaning.
    """
    name = JOURNAL_LABEL.sub("", " ".join(str(name).split()))
    return ITEM_CODE_TAIL.sub("", name).strip() or name.strip()


def _amount(text: str) -> float:
    """«1.234,56» → 1234.56."""
    return float(text.replace(".", "").replace(",", "."))


def items_from_journal(journal: str) -> list[Item]:
    """
    Items from the printed receipt text: name line(s), then «price qty total».

    Parameters
    ----------
    journal : str
        ``journal`` field of the official JSON.

    Returns
    -------
    list[Item]
        Empty when the item block is not found.
    """
    lines = journal.splitlines()
    start = next((i + 1 for i, line in enumerate(lines) if line.strip().startswith("Назив")),
                 None)
    if start is None:
        return []
    items: list[Item] = []
    name_parts: list[str] = []
    for line in lines[start:]:
        if line.strip() and set(line.strip()) <= SEPARATOR_CHARS:
            break
        numbers = JOURNAL_NUMBERS.match(line)
        if numbers and name_parts:
            items.append(Item(clean_name(" ".join(name_parts)), _amount(numbers.group(3))))
            name_parts = []
        elif line.strip():
            name_parts.append(line.strip())
    return items


def _items_from(rows: object, total_key: str) -> list[Item]:
    items = []
    for row in rows if isinstance(rows, list) else []:
        try:
            items.append(Item(clean_name(row["name"]), float(row[total_key])))
        except (KeyError, TypeError, ValueError):
            continue
    return items


def _fetch_once(invoice: Invoice, net: Net) -> tuple[list[Item], str, bool]:
    """
    One attempt to get the items and shop name from the tax site.

    Official JSON first (one request, also has the shop name), then the page
    token and ``POST /specifications``, then the JSON ``journal`` text.

    Parameters
    ----------
    invoice : Invoice
        Parsed QR.
    net : Net
        Network access.

    Returns
    -------
    tuple[list[Item], str, bool]
        Items (empty when every source failed), the business name ("" if unknown) and
        whether a request failed, so another attempt makes sense.
    """
    merchant, journal, failed = "", "", False
    try:
        data = json.loads(net.get(invoice.url, {"Accept": "application/json"}))
        request = data.get("invoiceRequest") or {}
        merchant = str(request.get("businessName") or "").strip()
        journal = str(data.get("journal") or "")
        items = _items_from(request.get("items"), "totalPrice")
        if items:
            return items, merchant, False
    except (requests.RequestException, ValueError, AttributeError) as e:
        logger.warning("Receipt JSON failed: %s", type(e).__name__)
        failed = True
    try:
        page = net.get(invoice.url, {"Accept": "text/html"}).decode("utf-8", "replace")
        token = TOKEN_RE.search(page)
        if token:
            data = json.loads(net.post(
                SPECIFICATIONS_URL,
                {"invoiceNumber": invoice.number, "token": token.group(1)}, {}))
            items = _items_from(data.get("items") if data.get("success") else [], "total")
            if items:
                return items, merchant, False
    except (requests.RequestException, ValueError, AttributeError) as e:
        logger.warning("Receipt specifications failed: %s", type(e).__name__)
        failed = True
    return items_from_journal(journal), merchant, failed


def fetch_items(invoice: Invoice, net: Net) -> tuple[list[Item], str]:
    """
    Items and shop name from the tax site, asked again while its requests fail.

    Parameters
    ----------
    invoice : Invoice
        Parsed QR.
    net : Net
        Network access.

    Returns
    -------
    tuple[list[Item], str]
        Items (empty when every attempt failed) and the business name ("" if unknown).
    """
    started = time.monotonic()
    items, merchant, failed = _fetch_once(invoice, net)
    for pause in RETRY_PAUSES_SEC:
        if items or not failed or time.monotonic() - started + pause > RETRY_BUDGET_SEC:
            break
        time.sleep(pause)
        items, merchant, failed = _fetch_once(invoice, net)
    return items, merchant


# ---------- Category ----------

def _prompt(items: list[Item], categories: list[str], hints: str = "") -> str:
    cats = "\n".join(f"- {c}" for c in categories)
    lines = "\n".join(f"{i}. {it.name} — {it.total:g} дин" for i, it in enumerate(items, 1))
    return (
        "Это позиции сербского кассового чека. Для каждой выбери ровно одну категорию "
        f"из списка.\n\nКатегории:\n{cats}\n\n{hints}Позиции:\n{lines}\n\n"
        'Ответ — только JSON без пояснений: {"categories": ["<категория позиции 1>", ...]}, '
        "столько же элементов и в том же порядке, что позиции."
    )


def categorize(items: list[Item], categories: list[str],
               model: str = photo_input.DEFAULT_LLM_MODEL, hints: str = "") -> list[str]:
    """
    One Category per item, from one text call to Claude.

    Parameters
    ----------
    items : list[Item]
        Receipt items.
    categories : list[str]
        Categories from Config.
    model : str
        Claude model.
    hints : str
        ``category_memory.Memory.hints`` block for the prompt.

    Returns
    -------
    list[str]
        Same length as ``items``; an unknown or missing answer snaps to a Config Category.
    """
    if not os.getenv("ANTHROPIC_API_KEY"):
        raise RuntimeError("ANTHROPIC_API_KEY is not set — cannot sort the receipt items.")
    resp = llm.client().messages.create(
        model=model, max_tokens=LLM_MAX_TOKENS,
        messages=[{"role": "user", "content": _prompt(items, categories, hints)}])
    answer = llm.extract_json_object(llm.reply_text(resp)).get("categories") or []
    if not isinstance(answer, list):
        answer = []
    return [_snap_category(answer[i] if i < len(answer) else None, categories)
            for i in range(len(items))]


def _comment(names: list[str]) -> str:
    """«Doritos ×2, Pringles», cut to ``photo_input.MAX_COMMENT_LEN``."""
    counts = Counter(names)
    parts = [n if counts[n] == 1 else f"{n} ×{counts[n]}" for n in dict.fromkeys(names)]
    comment = ", ".join(parts)
    limit = photo_input.MAX_COMMENT_LEN
    return comment if len(comment) <= limit else comment[: limit - 1].rstrip(", ") + "…"


def group_by_category(items: list[Item], categories: list[str]) -> list[dict]:
    """
    One expense per Category in first-seen order; amounts summed in Python.

    Parameters
    ----------
    items : list[Item]
        Receipt items.
    categories : list[str]
        Category of each item, same order.

    Returns
    -------
    list[dict]
        ``comment``, ``amount``, ``category`` and ``products`` (how many different items) per Category.
    """
    groups: dict[str, list[Item]] = {}
    for item, category in zip(items, categories):
        groups.setdefault(category, []).append(item)
    return [{"comment": _comment([it.name for it in group]),
             "amount": round(sum(it.total for it in group), 2),
             "category": category,
             "products": len({it.name for it in group})}
            for category, group in groups.items()]


def already_entered(rows: list[Row], number: str) -> str:
    """
    Warning line when a Data row already has this receipt number.

    Parameters
    ----------
    rows : list[Row]
        Data rows.
    number : str
        Invoice number from the QR; "" (receipt read from the photo) is never checked.

    Returns
    -------
    str
        «⚠️ Этот чек уже внесён <date>», or "" when the number is new.
    """
    if not number:
        return ""
    for row in rows:
        if row.receipt.strip() == number:
            return ALREADY_ENTERED.format(date=row.date_text or "?")
    return ""


# ---------- entry point ----------

def read_receipt(image_bytes: bytes, media_type: Optional[str], categories: list[str],
                 currencies: list[str], today: str, who: str, default_currency: str,
                 *, net: Net = DEFAULT_NET,
                 vision: Callable[..., dict] = photo_input.extract_receipt,
                 memory: Optional[Memory] = None) -> dict:
    """
    Read a receipt photo: by the fiscal QR when there is one, else by Claude Vision.

    Parameters
    ----------
    image_bytes : bytes
        The photo.
    media_type : str or None
        Its mime type.
    categories, currencies : list[str]
        From Config.
    today : str
        DD.MM.YYYY in ``TZ_NAME``, for the Vision path.
    who : str
        Spender.
    default_currency : str
        For the Vision path.
    net : Net
        Network access to the tax site.
    vision : callable
        ``photo_input.extract_receipt`` or a test stand-in.
    memory : Memory or None
        Past Expenses and Corrections: Category hints. Vision gets only the common
        ones, since the item names are not known before it reads the photo.

    Returns
    -------
    dict
        ``photo_input.extract_receipt`` keys (``expenses``, ``merchant``, ``note``) plus
        ``source`` («qr» / «photo»), ``receipt`` (invoice number or "") and ``total``
        (receipt total or None). A receipt that is not a sale has ``reply`` (text to
        send) and no expenses.
    """
    memory = memory or Memory()
    invoice = None
    url = find_qr_url(image_bytes)
    if url:
        invoice = parse_url(url)
    if invoice is not None and not invoice.is_sale:
        return {"expenses": [], "merchant": "", "note": "", "source": "qr",
                "receipt": invoice.number, "total": invoice.total, "reply": NOT_A_SALE}
    if invoice is not None:
        items, merchant = fetch_items(invoice, net)
        try:
            categories_of = (categorize(items, categories,
                                        hints=memory.hints([it.name for it in items]))
                             if items else [])
        except Exception as err:  # noqa: BLE001 - Claude down: read the photo instead
            logger.warning("Receipt items not sorted: %s", type(err).__name__)
            items = []
        if items:
            expenses = group_by_category(items, categories_of)
            date = invoice.time.astimezone(clock.family_tz()).strftime(DATE_FMT)
            for e in expenses:
                e["currency"] = RECEIPT_CURRENCY
                e["date"] = date
                e["receipt"] = invoice.number
            items_sum = round(sum(it.total for it in items), 2)
            note = ""
            if abs(items_sum - invoice.total) > TOTAL_TOLERANCE:
                note = TOTAL_MISMATCH.format(
                    items=format_amount(items_sum, RECEIPT_CURRENCY),
                    total=format_amount(invoice.total, RECEIPT_CURRENCY))
            return {"expenses": expenses, "merchant": merchant, "note": note,
                    "source": "qr", "receipt": invoice.number, "total": invoice.total}
    result = vision(image_bytes, media_type, categories, currencies, today, who,
                    default_currency, hints=memory.hints())
    hint = CLOSE_UP_HINT if invoice is None else NO_ITEMS_BY_QR.format(
        total=format_amount(invoice.total, RECEIPT_CURRENCY))
    note = "\n".join(n for n in (result.get("note", ""), hint) if n)
    return {**result, "note": note, "source": "photo", "receipt": "", "total": None}

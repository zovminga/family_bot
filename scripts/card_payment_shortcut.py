#!/usr/bin/env python3
"""Make one signed iPhone shortcut per person for Card payment (README step 7).

For each Telegram id the script makes a new key and a shortcut file that
POSTs ``{"key": <key>, "text": <Shortcut Input>}`` to ``<url>/card-payment``.
It signs the files with the macOS ``shortcuts`` tool (needs the Mac signed in
to iCloud) and prints the ``CARD_PAYMENT_KEYS`` value for Render.

The files hold the keys: AirDrop them, do not put them in the repo or a chat.

Usage:
  python3 scripts/card_payment_shortcut.py https://<name>.onrender.com <id1> [<id2> ...]
"""
from __future__ import annotations

import argparse
import plistlib
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

CARD_PAYMENT_PATH = "card-payment"  # same as family_bot.web.CARD_PAYMENT_PATH
KEY_BYTES = 32
OUT_DIR = Path.home() / "Desktop"
NAME = "Оплата картой"
# Object replacement character: where a variable sits inside a text field.
ATTACHMENT = "￼"


def _text(value: str) -> dict:
    """A plain text field."""
    return {"Value": {"string": value, "attachmentsByRange": {}},
            "WFSerializationType": "WFTextTokenString"}


def _shortcut_input() -> dict:
    """A text field holding the Shortcut Input variable."""
    return {"Value": {"string": ATTACHMENT,
                      "attachmentsByRange": {"{0, 1}": {"Type": "ExtensionInput"}}},
            "WFSerializationType": "WFTextTokenString"}


def shortcut(url: str, key: str) -> dict:
    """
    The shortcut as a property list: one «Get Contents of URL» action.

    Parameters
    ----------
    url : str
        Bot address, e.g. ``https://name.onrender.com``.
    key : str
        This person's Card payment key.

    Returns
    -------
    dict
        Ready for ``plistlib.dump``.
    """
    body = {"Value": {"WFDictionaryFieldValueItems": [
        {"WFItemType": 0, "WFKey": _text("key"), "WFValue": _text(key)},
        {"WFItemType": 0, "WFKey": _text("text"), "WFValue": _shortcut_input()},
    ]}, "WFSerializationType": "WFDictionaryFieldValue"}
    return {
        "WFWorkflowClientVersion": "2607.0.2",
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": 463140863,
                           "WFWorkflowIconGlyphNumber": 59511},
        "WFWorkflowTypes": [],
        "WFWorkflowInputContentItemClasses": ["WFStringContentItem"],
        "WFWorkflowImportQuestions": [],
        "WFWorkflowActions": [{
            "WFWorkflowActionIdentifier": "is.workflow.actions.downloadurl",
            "WFWorkflowActionParameters": {
                "WFURL": f"{url.rstrip('/')}/{CARD_PAYMENT_PATH}",
                "WFHTTPMethod": "POST",
                "WFHTTPBodyType": "JSON",
                "WFJSONValues": body,
            },
        }],
    }


def write_signed(data: dict, out: Path) -> None:
    """Write the shortcut and sign it so any iPhone can add it."""
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "unsigned.shortcut"
        raw.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))
        subprocess.run(["shortcuts", "sign", "--mode", "anyone",
                        "--input", str(raw), "--output", str(out)], check=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("url", help="bot address on Render, https://<name>.onrender.com")
    parser.add_argument("ids", nargs="+", type=int, help="Telegram ids from ALLOWED_USERS")
    args = parser.parse_args()
    if not args.url.startswith("https://"):
        sys.exit("Адрес должен начинаться с https://")
    pairs = []
    for user_id in args.ids:
        key = secrets.token_urlsafe(KEY_BYTES)
        out = OUT_DIR / f"{NAME} {user_id}.shortcut"
        write_signed(shortcut(args.url, key), out)
        pairs.append(f"{key}:{user_id}")
        print(f"Файл: {out}")
    print("\nНа Render → Environment добавь переменную CARD_PAYMENT_KEYS со значением:\n")
    print(",".join(pairs))


if __name__ == "__main__":
    main()

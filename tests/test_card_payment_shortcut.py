"""scripts/card_payment_shortcut.py: the shortcut posts {key, text} to /card-payment."""
from __future__ import annotations

import plistlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import card_payment_shortcut as cps  # noqa: E402

from family_bot import web  # noqa: E402


def test_shortcut_posts_key_and_notification_text() -> None:
    data = cps.shortcut("https://bot.example.test/", "test-key")
    [action] = data["WFWorkflowActions"]
    params = action["WFWorkflowActionParameters"]
    assert action["WFWorkflowActionIdentifier"] == "is.workflow.actions.downloadurl"
    assert params["WFURL"] == f"https://bot.example.test/{web.CARD_PAYMENT_PATH}"
    assert (params["WFHTTPMethod"], params["WFHTTPBodyType"]) == ("POST", "JSON")
    key, text = params["WFJSONValues"]["Value"]["WFDictionaryFieldValueItems"]
    assert key["WFKey"]["Value"]["string"] == "key"
    assert key["WFValue"]["Value"]["string"] == "test-key"
    assert text["WFKey"]["Value"]["string"] == "text"
    assert text["WFValue"]["Value"]["attachmentsByRange"] == {"{0, 1}": {"Type": "ExtensionInput"}}
    plistlib.dumps(data, fmt=plistlib.FMT_BINARY)  # serializable

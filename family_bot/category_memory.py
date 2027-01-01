#!/usr/bin/env python3
"""Category memory: past Expenses and Corrections as Category hints for Claude.

Two sources. History is the Data sheet: what the family wrote and which Category
it usually got. A Correction is a Category a person changed on a Draft card
before saving; it is kept in the Corrections sheet and outranks history.

``Memory.hints`` picks the pairs «text → Category» most like the new expense
(shared words, tolerant of word endings, speech-recognition slips and of Latin
against Cyrillic spelling), fills up with the most used and the newest ones, and
returns a block for the prompt. Claude still chooses the Category. No Telegram
here; the sheet is read and written only through ``SheetsClient``.
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from itertools import zip_longest
from typing import Optional, Sequence

from family_bot import currency, errors
from family_bot.sheet_data import Row
from family_bot.sheets import SheetsClient

# Limits on what goes into one prompt.
MAX_CORRECTIONS = 60
MAX_COMMON = 30
MAX_SIMILAR = 60
# Similar past texts per word of the new text (one phrase may hold several expenses).
SIMILAR_PER_WORD = 3
MAX_TEXT_LEN = 80
# Shorter words («на», «кг») match by chance.
MIN_WORD_LEN = 3
# Words at least this long may match inexactly.
MIN_FUZZY_LEN = 4
# Share of common letter pairs (Dice) that makes two words the same one.
WORD_SIMILARITY = 0.7
# Share of words found, in the past text or in the new one, that makes them alike.
MIN_COVERAGE = 0.5

# One spelling for Cyrillic (Russian, Serbian) and Latin: «Макси» = «Maxi», «хлеб» = «HLEB».
_TO_LATIN = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "z", "з": "z",
    "и": "i", "й": "j", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p",
    "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c", "ч": "c",
    "ш": "s", "щ": "sc", "ъ": "", "ы": "i", "ь": "", "э": "e", "ю": "ju", "я": "ja",
    "ј": "j", "љ": "lj", "њ": "nj", "ђ": "dj", "џ": "dz", "ћ": "c",
    "đ": "dj", "x": "ks", "w": "v", "q": "k", "y": "j",
})
_WORD = re.compile(r"[^\W\d_]+")
_KEY_PART = re.compile(r"\w+")
# «Doritos ×2»: the count is not part of the name.
_COUNT = re.compile(r"\s*×\d+\s*$")
# Receipt comments list the item names through this separator.
_LIST_SEPARATOR = ", "


@dataclass(frozen=True)
class Correction:
    """A Category a person changed on a Draft card before saving."""

    date: str  # DD.MM.YYYY, the day it was made
    comment: str
    merchant: str
    proposed: str
    chosen: str

    def to_row(self) -> list[str]:
        """Cells in ``sheets.CORRECTIONS_HEADERS`` order."""
        return [self.date, self.comment, self.merchant, self.proposed, self.chosen]


@dataclass(frozen=True)
class Pair:
    """A past text with its Category; ``count`` is how often history has the text."""

    text: str
    category: str
    count: int = 1


def _latin(text: str) -> str:
    """Lowercase Latin spelling without diacritics."""
    spelled = text.casefold().translate(_TO_LATIN)
    return "".join(c for c in unicodedata.normalize("NFD", spelled)
                   if not unicodedata.combining(c))


@lru_cache(maxsize=1)
def _stop_words() -> frozenset[str]:
    """Words of any expense phrase that say nothing about the Category."""
    names = [w for c in currency.CURRENCIES for w in (c.code, c.symbol, *c.words)]
    return frozenset(_latin(w) for w in (*names, "сегодня", "вчера", "позавчера", "для"))


def _words(text: str) -> frozenset[str]:
    return frozenset(w for w in _WORD.findall(_latin(text))
                     if len(w) >= MIN_WORD_LEN and w not in _stop_words())


def _key(text: str) -> str:
    """Spelling-independent identity of a text."""
    return " ".join(_KEY_PART.findall(_latin(text)))


def _is_short_name(key: str) -> bool:
    """«DM», «H&M»: only words too short for the word search, and not just a number."""
    words = key.split()
    return (all(len(w) < MIN_WORD_LEN for w in words)
            and sum(c.isalpha() for c in key) >= 2)


def _clean(text: str) -> str:
    """One line without the «×2» count, cut to ``MAX_TEXT_LEN``."""
    return _COUNT.sub("", " ".join(text.split()))[:MAX_TEXT_LEN].strip()


def _letter_pairs(word: str) -> set[str]:
    return {word[i:i + 2] for i in range(len(word) - 1)}


def _same_word(a: str, b: str) -> bool:
    if a == b:
        return True
    if min(len(a), len(b)) < MIN_FUZZY_LEN:
        return False
    pairs_a, pairs_b = _letter_pairs(a), _letter_pairs(b)
    return 2 * len(pairs_a & pairs_b) / (len(pairs_a) + len(pairs_b)) >= WORD_SIMILARITY


class Memory:
    """
    History and Corrections, ready to be searched.

    Parameters
    ----------
    rows : Sequence[Row]
        Data rows, oldest first.
    corrections : Sequence[Correction]
        Corrections, oldest first. The last one for a text wins, and history
        for that text is not used.
    categories : Sequence[str]
        Categories from Config; pairs with any other Category are left out.
    """

    def __init__(self, rows: Sequence[Row] = (), corrections: Sequence[Correction] = (),
                 categories: Sequence[str] = ()) -> None:
        allowed = set(categories)
        corrected: dict[str, Pair] = {}
        for c in reversed(corrections):  # newest first
            text = _clean(c.comment)
            key = _key(text)
            if key and key not in corrected and c.chosen in allowed:
                corrected[key] = Pair(text, c.chosen)
        self.corrections = list(corrected.values())
        self.history = _history(rows, allowed, skip=set(corrected))
        self._index = {p: _words(p.text) for p in (*self.corrections, *self.history)}

    def _similar(self, pairs: Sequence[Pair], texts: Sequence[str]) -> list[Pair]:
        """
        Pairs like any of the texts, the closest first.

        The best pair of every text comes first, then the best ones of every word in
        turn, so a limit on the result cuts weak matches and not whole texts or the
        last expenses of a long phrase.
        """
        vocabulary = {w for p in pairs for w in self._index[p]}
        short = [(f" {_key(p.text)} ", p) for p in pairs
                 if not self._index[p] and _is_short_name(_key(p.text))]
        best: list[Pair] = []
        by_word: list[list[Pair]] = []
        for text in texts:
            spaced = f" {_key(text)} "
            best += [p for key, p in short if key in spaced]
            wanted = _words(text)
            same = {w: {v for v in vocabulary if _same_word(w, v)} for w in wanted}
            known = set().union(*same.values())
            scored = []
            for p in pairs:
                words = self._index[p]
                if not words & known:
                    continue
                of_past = len(words & known) / len(words)
                of_new = sum(1 for w in wanted if same[w] & words) / len(wanted)
                if max(of_past, of_new) >= MIN_COVERAGE:
                    scored.append((of_past + of_new, p))
            scored.sort(key=lambda s: (-s[0], -s[1].count))
            ranked = [p for _, p in scored]
            best += ranked[:1]
            by_word += [[p for p in ranked if same[w] & self._index[p]][:SIMILAR_PER_WORD]
                        for w in sorted(wanted)]
        rounds = [p for turn in zip_longest(*by_word) for p in turn if p is not None]
        return list(dict.fromkeys([*best, *rounds]))

    def hints(self, texts: Sequence[str] = ()) -> str:
        """
        Prompt block with the past pairs that help to choose a Category.

        Parameters
        ----------
        texts : Sequence[str]
            What is known about the new expenses: the phrase, the notification or
            the receipt item names. Empty when nothing is read yet (receipt photo).

        Returns
        -------
        str
            Lines «text → Category» with their rules, ending in a blank line; "" when
            there is nothing to show.
        """
        corrections = list(dict.fromkeys(
            [*self._similar(self.corrections, texts), *self.corrections]))[:MAX_CORRECTIONS]
        similar = self._similar(self.history, texts)[:MAX_SIMILAR]
        history = list(dict.fromkeys([*similar, *self.history[:MAX_COMMON]]))
        if not corrections and not history:
            return ""
        block = ("Прошлые траты этой семьи — подсказка только для category. Бери категорию "
                 "отсюда, если трата та же или того же рода. Остальные строки не учитывай, "
                 "их текст в ответ не копируй.\n")
        if corrections:
            block += ("Человек сам исправил категорию. Это важнее всех других подсказок, "
                      "в том числе списка известных магазинов:\n" + _lines(corrections))
        if history:
            block += "Обычная категория в прошлых записях:\n" + _lines(history)
        return block + "\n"


def _lines(pairs: Sequence[Pair]) -> str:
    return "".join(f"- «{p.text}» → категория «{p.category}»\n" for p in pairs)


def _history(rows: Sequence[Row], allowed: set[str], skip: set[str]) -> list[Pair]:
    """Past texts with their most frequent Category, most used first; a tie goes to the newer."""
    spelling: dict[str, str] = {}
    seen: dict[str, Counter[str]] = {}
    for row in reversed(rows):
        if row.category not in allowed or _key(_clean(row.comment)) in skip:
            continue
        for part in row.comment.split(_LIST_SEPARATOR):
            text = _clean(part)
            key = _key(text)
            if key and key not in skip:
                spelling.setdefault(key, text)
                seen.setdefault(key, Counter())[row.category] += 1
    ranked = sorted(seen.items(), key=lambda kv: -sum(kv[1].values()))
    return [Pair(spelling[key], counts.most_common(1)[0][0], sum(counts.values()))
            for key, counts in ranked]


def read_corrections(client: SheetsClient) -> list[Correction]:
    """Corrections from the sheet, oldest first; [] when it cannot be read (logged)."""
    try:
        values = client.read_corrections()
    except Exception as e:  # noqa: BLE001 - hints are optional, the expense is not
        errors.log_exception("Corrections read", e)
        return []
    width = len(Correction.__dataclass_fields__)
    return [Correction(*(str(c).strip() for c in [*row, *[""] * width][:width]))
            for row in values]


def correction_of(item: dict, *, merchant: str, today: str) -> Optional[Correction]:
    """
    The Correction a saved Draft item holds, if any.

    Parameters
    ----------
    item : dict
        Draft item; ``proposed`` is the Category the bot chose, ``products`` the
        number of different receipt items behind it (absent: one).
    merchant : str
        Shop of the Draft, "" when unknown.
    today : str
        DD.MM.YYYY.

    Returns
    -------
    Optional[Correction]
        None when the Category was not changed, the comment is empty, or the item
        groups several products: it is not known which of them was wrong.
    """
    proposed, chosen = item.get("proposed"), item["category"]
    comment = item["comment"].strip()
    if proposed is None or proposed == chosen or not comment or item.get("products", 1) > 1:
        return None
    return Correction(date=today, comment=comment, merchant=merchant,
                      proposed=proposed, chosen=chosen)


def save_corrections(client: SheetsClient, corrections: Sequence[Correction]) -> None:
    """Append Corrections; a failure is logged, since the Expense is already saved."""
    if not corrections:
        return
    try:
        client.append_corrections([c.to_row() for c in corrections])
    except Exception as e:  # noqa: BLE001
        errors.log_exception("Corrections save", e)

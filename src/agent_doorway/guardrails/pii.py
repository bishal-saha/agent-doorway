"""Find personal data in text and replace it with ``[REDACTED:<kind>]`` before it leaves.

A pattern alone over-matches (every 16-digit number is not a card), so cards and IBANs must also
pass their checksum: the Luhn check for cards, mod-97 for IBANs. Phone numbers have no checksum,
so only the international form (starting with ``+``) is detected; national formats without ``+``
are not, by design, because they look like order numbers.
"""

import re
from collections import Counter
from collections.abc import Callable, Iterable

from agent_doorway.policy.model import PiiKind

# 13 to 19 digits, optionally split by single spaces or hyphens: "4111 1111 1111 1111".
CARD = re.compile(r"(?<![\w-])(?:\d[ -]?){12,18}\d(?![\w-])")
# Country code, check digits, then groups of four (with or without spaces), then a short tail.
# Upper case only, so a following ordinary word ("please") is never swallowed.
IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
# The local part may only start where a run of local-part characters starts (the lookbehind), so
# the regex can't restart at every "." of a long string: an unanchored version took ~9 s on a
# 100 KB input of "a.a.a...". Lengths follow the email standards (64 local, 63 per label).
EMAIL = re.compile(
    r"(?<![\w.%+-])[\w.%+-]{1,64}@(?:[^\W_](?:[\w-]{0,61}[^\W_])?\.){1,8}[^\W\d_]{2,24}(?![\w-])"
)
# "+" then digits with spaces, dots, hyphens or one pair of brackets; checked further below.
PHONE = re.compile(r"(?<![\w+])\+\d[\d .()-]{6,22}\d(?!\w)")


def luhn_ok(digits: str) -> bool:
    """The Luhn checksum used by every card number: double every second digit from the right."""
    if not digits.isdigit():
        return False
    total = 0
    for position, char in enumerate(reversed(digits)):
        value = int(char)
        if position % 2 == 1:
            value = value * 2 - 9 if value > 4 else value * 2
        total += value
    return total % 10 == 0


def iban_ok(candidate: str) -> bool:
    """ISO 13616: move the first four characters to the end, letters to numbers, mod 97 == 1."""
    iban = candidate.replace(" ", "").upper()
    if not 15 <= len(iban) <= 34 or not iban.isalnum():
        return False
    rearranged = iban[4:] + iban[:4]
    number = "".join(str(int(char, 36)) for char in rearranged)  # A=10 ... Z=35
    return int(number) % 97 == 1


def _card_ok(match: str) -> bool:
    return luhn_ok(re.sub(r"[ -]", "", match))


def _phone_ok(match: str) -> bool:
    digits = sum(char.isdigit() for char in match)
    return 8 <= digits <= 15 and match.count("(") == match.count(")") <= 1


DETECTORS: tuple[tuple[PiiKind, re.Pattern[str], Callable[[str], bool]], ...] = (
    # Order matters: a card is found before the phone rule could claim its digits.
    ("card", CARD, _card_ok),
    ("iban", IBAN, iban_ok),
    ("email", EMAIL, lambda _: True),
    ("phone", PHONE, _phone_ok),
)


def _replace(
    text: str,
    kind: PiiKind,
    pattern: re.Pattern[str],
    valid: Callable[[str], bool],
    counts: Counter[PiiKind],
) -> str:
    def replace(match: re.Match[str]) -> str:
        if not valid(match.group()):
            return match.group()  # looked like one but failed its check: leave it alone
        counts[kind] += 1
        return f"[REDACTED:{kind}]"

    return pattern.sub(replace, text)


def redact(text: str, kinds: Iterable[PiiKind]) -> tuple[str, Counter[PiiKind]]:
    """Replace every detected item of the requested kinds. Returns the new text and counts."""
    wanted = set(kinds)
    counts: Counter[PiiKind] = Counter()
    for kind, pattern, valid in DETECTORS:
        if kind in wanted:
            text = _replace(text, kind, pattern, valid, counts)
    return text, counts

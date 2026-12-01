import time
from collections import Counter

import pytest

from agent_doorway.guardrails.pii import iban_ok, luhn_ok, redact

ALL = ("card", "iban", "email", "phone")
CARD = "4111 1111 1111 1111"  # the standard Visa test number; passes the Luhn check
IBAN = "GB82 WEST 1234 5698 7654 32"  # the example IBAN from the ECBS standard


def test_luhn_known_values() -> None:
    assert luhn_ok("4111111111111111")
    assert not luhn_ok("4111111111111112")
    assert luhn_ok("79927398713")  # the textbook Luhn example
    assert not luhn_ok("")


def test_iban_known_values() -> None:
    assert iban_ok(IBAN)
    assert iban_ok(IBAN.replace(" ", ""))
    assert not iban_ok(IBAN.replace("5698", "5699"))
    assert not iban_ok("GB82")


@pytest.mark.parametrize("card", [CARD, CARD.replace(" ", "-"), CARD.replace(" ", "")])
def test_card_with_spaces_and_hyphens_redacted(card: str) -> None:
    text, counts = redact(f"My card is {card}, expiry 09/28.", ALL)
    assert text == "My card is [REDACTED:card], expiry 09/28."
    assert counts == Counter({"card": 1})


def test_invalid_luhn_card_kept() -> None:
    text = "Ticket 4111 1111 1111 1112 was closed."
    assert redact(text, ALL) == (text, Counter())


def test_iban_redacted_without_eating_next_word() -> None:
    text, counts = redact(f"Refund to {IBAN} please, or {IBAN.replace(' ', '')} OK.", ALL)
    assert text == "Refund to [REDACTED:iban] please, or [REDACTED:iban] OK."
    assert counts == Counter({"iban": 2})


def test_email_redacted() -> None:
    text, counts = redact("Mail me at priya.n+orders@example.co.in today.", ALL)
    assert text == "Mail me at [REDACTED:email] today."
    assert counts == Counter({"email": 1})


@pytest.mark.parametrize("phone", ["+91 98765 43210", "+1 (415) 555-0132", "+44.20.7946.0958"])
def test_international_phone_redacted(phone: str) -> None:
    text, counts = redact(f"Call {phone} after 6.", ALL)
    assert text == "Call [REDACTED:phone] after 6."
    assert counts == Counter({"phone": 1})


def test_counts_per_kind() -> None:
    text = f"{CARD} / {CARD} / a@b.io / +91 98765 43210 / {IBAN}"
    _, counts = redact(text, ALL)
    assert counts == Counter({"card": 2, "email": 1, "phone": 1, "iban": 1})


def test_only_requested_kinds() -> None:
    text, counts = redact(f"{CARD} and a@b.io", ["email"])
    assert text == f"{CARD} and [REDACTED:email]"
    assert counts == Counter({"email": 1})


@pytest.mark.parametrize(
    "text",
    [
        "Order KO-100234 shipped on 2026-12-01.",
        "Total ₹4,999.00 for order 12345678.",
        "Size 42, colour 0451, SKU 7701-2233-44.",
        "Call me on 98765 43210.",  # national format without +: documented as not detected
        "The 2-person tent weighs 1.8 kg.",
    ],
)
def test_order_ids_dates_amounts_not_redacted(text: str) -> None:
    assert redact(text, ALL) == (text, Counter())


@pytest.mark.parametrize(
    "text",
    ["a." * 50_000, "1-" * 50_000, "x@" + "x." * 50_000, "+1" + " 2" * 50_000, "a" * 100_000],
)
def test_redaction_is_fast_on_adversarial_input(text: str) -> None:
    # One 100 KB request must not stall the gateway (the email pattern was quadratic: ~9 s).
    # Linear patterns take ~0.25 s here; 2 s leaves room for a busy machine and still fails
    # clearly for a quadratic pattern.
    started = time.perf_counter()
    redact(text, ALL)
    assert time.perf_counter() - started < 2.0


def test_unicode_email_redacted() -> None:
    text, counts = redact("Write to jörg@example.com please.", ALL)
    assert text == "Write to [REDACTED:email] please."
    assert counts == Counter({"email": 1})

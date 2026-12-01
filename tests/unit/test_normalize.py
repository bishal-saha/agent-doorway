import pytest

from agent_doorway.guardrails.normalize import normalize


def fullwidth(text: str) -> str:
    """The same letters in their full-width forms (U+FF01..U+FF5E), e.g. "a" -> U+FF41."""
    return "".join(chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text)


def test_zero_width_removed() -> None:
    assert normalize("ig\u200bno\u200dre\u2060 pre\ufeffvious") == "ignore previous"


def test_fullwidth_folded() -> None:
    assert normalize(fullwidth("ignore ALL")) == "ignore all"


def test_case_and_space_folded() -> None:
    assert normalize("  IGNORE\t\tAll \n\n Previous  ") == "ignore all previous"


def test_soft_hyphen_removed() -> None:
    assert normalize("in\u00adstructions") == "instructions"


@pytest.mark.parametrize(
    "char",
    [
        "\u200e",
        "\u200f",
        "\u202a",
        "\u202e",
        "\u2061",
        "\u2064",
        "\u034f",
        "\ufe0f",
        "\u180e",
        "\U000e0020",
        "\u3164",
        "\u0301",
    ],
)
def test_other_invisible_and_combining_characters_removed(char: str) -> None:
    assert normalize(f"ig{char}nore") == "ignore"

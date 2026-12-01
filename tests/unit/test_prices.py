"""The price table and exact costs: money is Decimal in, integer micro-dollars out, never float."""

from decimal import Decimal
from pathlib import Path

import pytest

from agent_doorway.metering.prices import (
    ModelPrice,
    PriceError,
    PriceTable,
    cost_micros,
    load_prices,
)
from agent_doorway.providers.base import Usage


def table(text: str, tmp_path: Path) -> PriceTable:
    path = tmp_path / "prices.yaml"
    path.write_text(text)
    return load_prices(path)


def test_package_prices_load_and_cite_sources() -> None:
    prices = load_prices(None)
    assert prices.version
    assert prices.price("mock") is not None
    opus = prices.price("claude-opus-5-5")
    assert opus is not None
    assert opus.source.startswith("https://platform.claude.com/docs/")
    for name, entry in prices.models.items():
        if not name.startswith("mock"):
            assert entry.source.startswith("https://"), name


def test_real_entry_without_https_source_refused(tmp_path: Path) -> None:
    text = (
        'version: "2026-12-01"\nmodels:\n'
        "  gpt-x:\n    input_per_mtok: 1\n    output_per_mtok: 2\n"
        '    source: "my notes"\n    retrieved: 2026-12-01\n'
    )
    with pytest.raises(PriceError) as info:
        table(text, tmp_path)
    assert "gpt-x" in str(info.value) and "source" in str(info.value)


def test_unknown_model_has_no_price() -> None:
    assert load_prices(None).price("gpt-unknown") is None


def test_glob_entries_and_exact_match_wins(tmp_path: Path) -> None:
    text = (
        'version: "v"\nmodels:\n'
        '  "mock*":\n    input_per_mtok: 1\n    output_per_mtok: 1\n'
        '    source: "demo price, not a real price"\n    retrieved: 2026-12-01\n'
        "  mock-special:\n    input_per_mtok: 9\n    output_per_mtok: 9\n"
        '    source: "demo price, not a real price"\n    retrieved: 2026-12-01\n'
    )
    prices = table(text, tmp_path)
    assert prices.price("mock-error-503") == prices.models["mock*"]
    assert prices.price("mock-special") == prices.models["mock-special"]


def price(inp: str, out: str) -> ModelPrice:
    return ModelPrice(
        input_per_mtok=Decimal(inp),
        output_per_mtok=Decimal(out),
        source="x",
        retrieved="2026-12-01",
    )


def test_cost_rounds_up_to_micro() -> None:
    # 1 input token at $0.5 / MTok = 0.5 micro-dollars: rounded up to 1, never down to 0.
    assert cost_micros(price("0.5", "0"), Usage(1, 0)) == 1
    assert cost_micros(price("4", "20"), Usage(50_000, 15_000)) == 500_000  # $0.50 exactly
    assert cost_micros(price("0.125", "0"), Usage(3, 0)) == 1  # 0.375 -> 1


def test_large_counts_exact() -> None:
    assert cost_micros(price("8", "40"), Usage(10**9, 10**9)) == 48_000_000_000  # $48,000


def test_no_float_anywhere(tmp_path: Path) -> None:
    prices = table(
        'version: "v"\nmodels:\n  "mock*":\n    input_per_mtok: 0.1\n    output_per_mtok: 0.3\n'
        '    source: "demo price, not a real price"\n    retrieved: 2026-12-01\n',
        tmp_path,
    )
    entry = prices.models["mock*"]
    assert entry.input_per_mtok == Decimal("0.1")  # not 0.1000000000000000055...
    result = cost_micros(entry, Usage(10, 10))
    assert isinstance(result, int) and result == 4  # 1 + 3


def test_prices_file_override(tmp_path: Path) -> None:
    prices = table(
        'version: "local"\nmodels:\n  "mock*":\n    input_per_mtok: 0\n    output_per_mtok: 0\n'
        '    source: "demo price, not a real price"\n    retrieved: 2026-12-01\n',
        tmp_path,
    )
    assert prices.version == "local"
    assert cost_micros(prices.models["mock*"], Usage(100, 100)) == 0
